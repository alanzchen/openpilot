"""No-output production contracts plus host-only Gen2 TX policy and end-to-end replay."""
import pytest

from opendbc.can import CANPacker
from opendbc.car import structs
from opendbc.car.mazda.gen2can import acc_command, steering_command
from opendbc.car.mazda.tests.gen2_fixture import Replay, control, decoded_acc, packets
from opendbc.safety.tests.libsafety import libsafety_py

libsafety_py.ffi.cdef("extern safety_config current_safety_config;")

Model = structs.CarParams.SafetyModel


@pytest.fixture(scope="module", params=[False, True], ids=["debug", "release"])
def native(request):
  # Use the standard builder so the repository's instrumented coverage gate
  # also sees both native variants. Keep the shared library binding unchanged.
  path = libsafety_py._build_libsafety(release=request.param)
  library = libsafety_py.ffi.dlopen(path)
  yield library
  libsafety_py.ffi.dlclose(library)


def packet(frame):
  addr, data, bus = frame
  return libsafety_py.make_CANPacket(addr, bus, data)


def tx(lib, frame):
  return lib.safety_tx_hook(packet(frame))


def changed(frame, index, mask, checksum=True):
  addr, payload, bus = frame
  data = bytearray(payload)
  data[index] ^= mask
  if checksum:
    data[7] = (sum(data[:7]) + (0x2A if addr == 0x220 else 0x53)) & 255
  return addr, bytes(data), bus


def test_native_policy_catalog(native):
  native.init_tests()
  assert native.safety_test_mazda_gen2_start()
  cfg = native.current_safety_config
  assert cfg.disable_forwarding and cfg.rx_checks_len == 11 and cfg.tx_msgs_len == 2
  tx_rows = [cfg.tx_msgs[i] for i in range(cfg.tx_msgs_len)]
  assert {(m.addr, m.bus, m.len) for m in tx_rows} == {(0x249, 1, 8), (0x220, 2, 8)}
  assert all(m.check_relay and m.check_relay_immediately and not m.disable_static_blocking for m in tx_rows)
  rx_rows = [cfg.rx_checks[i].msg[0] for i in range(cfg.rx_checks_len)]
  assert all(m.len == 8 and not m.ignore_quality_flag for m in rx_rows)
  assert {(m.addr, m.bus, m.frequency) for m in rx_rows} == {
    (0x082, 0, 50), (0x09D, 0, 10), (0x09F, 0, 50), (0x43F, 0, 20), (0x220, 0, 50), (0x44A, 0, 10),
    (0x24B, 1, 50), (0x202, 2, 100), (0x215, 2, 30), (0x217, 2, 30), (0x228, 2, 20),
  }
  assert {m.addr for m in rx_rows if not m.ignore_checksum} == {0x220}


@pytest.mark.parametrize("word", (0, 1, 2, 3, 4, 8, 9, 10, 16, 32, 66, 130, 65535))
@pytest.mark.parametrize("experience", (0, 32))
def test_production_dispatch_never_selects_review_hooks(native, word, experience):
  lib = native
  lib.init_tests()
  lib.set_alternative_experience(experience)
  assert lib.set_safety_hooks(Model.mazda, word) == (-1 if word else 0)
  assert lib.get_current_safety_mode() == (Model.noOutput if word else Model.mazda)
  assert lib.get_current_safety_param() == 0
  for state in (1, 2):
    for frame in packets(cruise=state):
      lib.safety_rx_hook(packet(frame))
  if word != 0:
    assert not lib.get_controls_allowed()
    assert lib.safety_fwd_hook(0, 0x220) == -1
    assert not tx(lib, (0x243, bytes(8), 0))
  for allowed in (False, True):
    lib.set_controls_allowed(allowed)
    for bus in range(3):
      for addr in (0x220, 0x249):
        assert not tx(lib, (addr, bytes(8), bus))
  lib.set_alternative_experience(0)
  assert lib.set_safety_hooks(Model.noOutput, 0) == 0
  rig = Replay()
  steer, acc = rig.arm()
  assert not tx(lib, steer) and not tx(lib, acc)


def test_stock_aol_initializer_still_has_independent_rejection(native):
  native.init_tests()
  native.set_alternative_experience(32)
  assert native.set_safety_hooks(Model.noOutput, 0) == 0
  try:
    for word in (1, 2, 8, 10, 65535):
      cfg = native.safety_test_mazda_stock_init(word)
      assert cfg.tx_msgs_len == 0 and cfg.tx_msgs == libsafety_py.ffi.NULL
      assert native.get_current_safety_mode() == Model.noOutput
      assert not native.get_controls_allowed()
      assert native.aol_get_request_mask() == native.aol_get_permission_mask() == 0
  finally:
    native.set_alternative_experience(0)
    assert native.set_safety_hooks(Model.noOutput, 0) == 0


def test_cross_generation_and_alternative_experience(native):
  native.init_tests()
  native.set_alternative_experience(32)
  assert not native.safety_test_mazda_gen2_start()
  rig = Replay(safety=native)
  assert not rig.step()
  assert not native.get_controls_allowed()
  assert not native.get_acc_main_on() or rig.state.cruiseState.available
  for cruise in range(8):
    rig.step(cruise=1)
    rig.step(cruise=cruise)
    assert native.get_acc_main_on() == (cruise in (1, 2, 4))
    assert native.get_cruise_engaged_prev() == (cruise == 2)
    assert native.get_controls_allowed() == (cruise == 2)
  rig.arm()
  assert native.get_controls_allowed()
  assert native.aol_get_permission_mask() == native.aol_get_request_mask() == 0
  assert native.safety_fwd_hook(0, 0x220) == -1
  for addr, bus in ((0x243, 0), (0x09D, 0), (0x440, 0), (0x220, 0), (0x249, 2), (0x249, 0), (0x220, 1)):
    assert not tx(native, (addr, bytes(8), bus))
  native.set_safety_hooks(Model.mazda, 0)
  assert not tx(native, (0x249, bytes(8), 1))


def test_full_controller_to_native_parity(native):
  rig = Replay(safety=native)
  rig.step(cruise=1)
  counts = {0x249: 0, 0x220: 0}
  for tick in range(600):
    frames = rig.step(control(torque=1. if tick < 215 else -1., accel=-4. if tick < 250 else 3.))
    assert native.get_controls_allowed() and native.safety_config_valid()
    for frame in frames:
      addr, data, _ = frame
      assert tx(native, frame), (tick, addr, data.hex())
      counts[addr] += 1
      if addr == 0x220:
        assert decoded_acc(data) == (1300 if tick < 250 else 2400)
  assert counts == {0x249: 600, 0x220: 300}
  assert not rig.step(control(enabled=False))
  assert not native.get_controls_allowed()
  for frame in frames:
    assert not tx(native, frame)


@pytest.mark.parametrize("signals", ({"fast": 1}, {"slow": 1}, {"gas": 1}, {"gas": 512}, {"cancel": 1},
                                     {"cruise": 0}, {"cruise": 4}, {"cruise": 7}, {"enabled": 0}, {"gear": 13}, {"gear": 12},
                                     {"driver": 1401}, {"driver": -1401}, {"cpu": {"CPU_1_STATE": 2}}, {"cpu": {"CPU_3_VIOL": 1}}))
def test_immediate_revocation_and_no_silent_rearm(native, signals):
  rig = Replay(safety=native)
  candidates = rig.arm()
  assert native.get_controls_allowed()
  assert not rig.step(**signals)
  assert not native.get_controls_allowed()
  assert all(not tx(native, frame) for frame in candidates)
  assert not rig.step() and not native.get_controls_allowed()
  steer, acc = rig.arm()
  assert tx(native, steer) and tx(native, acc)


@pytest.mark.parametrize("source", ("STEER", "BRAKE_PEDAL", "BRAKE_PEDAL_SLOW", "CRZ_BTNS", "ENGINE_DATA",
                                    "WHEEL_SPEEDS", "SPEED", "TI_FEEDBACK", "ACC", "GEAR", "CRUZE_STATE"))
def test_each_rx_deadline_and_stale_recovery(native, source):
  rig = Replay(safety=native)
  candidates = rig.arm()
  for _ in range(26):
    rig.step(omit=(source,))
  assert not native.get_controls_allowed() and not rig.port.candidates
  assert all(not tx(native, frame) for frame in candidates)
  assert not rig.step() and not native.get_controls_allowed()
  steer, acc = rig.arm()
  assert tx(native, steer) and tx(native, acc)
  native.set_timer(rig.now // 1000 + 2_000_000)
  native.safety_tick()
  assert not native.get_controls_allowed()


@pytest.mark.parametrize("failure", ("dlc", "bus", "checksum", "echo", "legacy", "relay", "extended", "rejected", "fd"))
def test_malformed_rx_and_relay(native, failure):
  rig = Replay(safety=native)
  steer, acc = rig.arm()
  bad = packet((0x24B, bytes(8), 1))
  if failure == "dlc":
    bad[0].data_len_code = 7
  elif failure == "bus":
    bad[0].bus = 0
  elif failure == "checksum":
    bad = packet((0x220, bytes(8), 0))
  elif failure == "echo":
    bad[0].returned = 1
  elif failure == "extended":
    bad[0].extended = 1
  elif failure == "fd":
    bad[0].fd = 1
    bad[0].data[6] = bad[0].data[7] = 0x33
  elif failure == "rejected":
    bad[0].rejected = 1
  elif failure == "legacy":
    bad[0].addr = 0x24A
  elif failure == "relay":
    bad = packet(acc)
  native.safety_rx_hook(bad)
  assert not native.get_controls_allowed()
  assert not tx(native, steer) and not tx(native, acc)
  assert native.get_relay_malfunction() == (failure == "relay")


def test_steering_layout_counter_rate_and_integrity(native):
  p = CANPacker("mazda_2019")
  rig = Replay(safety=native)
  steer, _ = rig.arm()
  for i, mask in ((2, 1), (3, 2), (4, 0x80), (5, 1), (6, 1)):
    assert not tx(native, changed(steer, i, mask))
  assert not tx(native, changed(steer, 7, 1, False))
  assert not tx(native, (0x249, steer[1][:7], 1))
  assert not tx(native, (0x249, steer[1] + bytes(4), 1))
  for illegal in (46, -46, 8001, -8001, 32767, -32768):
    assert not tx(native, steering_command(p, illegal, 0))
  assert tx(native, steer)
  assert not tx(native, steer)
  assert not tx(native, steering_command(p, 90, 1))
  next_steer, = rig.step()
  assert tx(native, next_steer)
  assert not tx(native, steering_command(p, 135, 1))


def test_request_is_required_per_axis_and_expires(native):
  rig = Replay(safety=native)
  steer, acc = rig.arm()
  native.safety_test_mazda_gen2_request(True, True, False, False)
  assert not tx(native, acc)
  native.safety_test_mazda_gen2_request(True, False, True, False)
  assert not tx(native, steer)
  native.safety_test_mazda_gen2_request(True, True, True, False)
  native.set_timer(rig.now // 1000 + 30_001)
  assert not tx(native, steer) and not tx(native, acc)
  assert not native.get_controls_allowed()


def test_acc_h1_controls_bounds_checksum_passthrough_and_cadence(native):
  p = CANPacker("mazda_2019")
  rig = Replay(safety=native)
  assert not rig.step(cruise=1)
  stock = rig.ci.CS.gen2.stock_acc
  for raw in (0, 1300, 2000, 2400, 4095):
    assert not tx(native, acc_command(p, stock, raw, False, False))
  # A TX attempt without active intent invalidates the pending READY.
  _, pending = rig.step()
  assert not native.get_controls_allowed() and not tx(native, pending)
  _, acc = rig.arm()
  for raw in (0, 1299, 2401, 4095):
    assert not tx(native, acc_command(p, stock, raw, False, False))
  for i, mask in ((0, 1), (1, 64), (2, 4), (3, 255), (4, 1), (5, 8), (6, 1), (6, 2), (6, 64), (6, 66)):
    assert not tx(native, changed(acc, i, mask))
  assert not tx(native, changed(acc, 7, 128, False))
  assert tx(native, acc)
  assert not tx(native, acc)
  rig.step()
  assert not tx(native, acc)
  rig.step(omit=("ACC",))
  assert tx(native, acc)
  rig.step(omit=("ACC",))
  rig.step(omit=("ACC",))
  assert not tx(native, acc)
  native.set_controls_allowed(False)
  assert not tx(native, acc_command(p, stock, 2000, False, False))


def test_stopped_hold_resume_and_timer_wrap(native):
  rig = Replay(safety=native)
  rig.now = (2**32 - 400_000) * 1000
  rig.step(cruise=1)
  p = CANPacker("mazda_2019")
  for tick in range(620):
    frames = rig.step(control(accel=.5, resume=True), speed=0, resume=int(tick >= 80))
    if tick in (0, 50, 180, 600):
      stock = rig.ci.CS.gen2.stock_acc
      assert not tx(native, acc_command(p, stock, 2000, False, True))
      assert not tx(native, acc_command(p, stock, 2050, 50 <= tick < 600, False))
    for frame in frames:
      assert tx(native, frame), (tick, frame)
      if frame[0] == 0x220:
        assert bool(frame[1][6] & 0x40) == (80 <= tick < 130)
        assert bool(frame[1][6] & 2) == (50 <= tick < 600 and not 80 <= tick < 130)


@pytest.mark.parametrize("kind", ("brake_complement", "speed", "wheels", "legacy_cam", "second_panda"))
def test_disagreement_rejects_steer_and_acc(native, kind):
  rig = Replay(safety=native)
  steer, acc = rig.arm()
  p = CANPacker("mazda_2019")
  if kind == "speed":
    frames = packets(omit=("SPEED",), extra=(p.make_can_msg("SPEED", 2, {"SPEED": 0}),))
  elif kind == "wheels":
    frames = packets(speed=0, omit=("WHEEL_SPEEDS",),
                     extra=(p.make_can_msg("WHEEL_SPEEDS", 2, {"FL": 1, "FR": -1, "RL": 0, "RR": 0}),))
  elif kind == "brake_complement":
    frames = packets(omit=("BRAKE_PEDAL",), extra=((0x9F, bytes(8), 0),))
  elif kind == "legacy_cam":
    frames = packets(extra=((0x243, bytes(8), 2),))
  else:
    frames = packets(extra=((0x101, bytes(8), 4),))
  assert not rig.step(frames=frames)
  assert not native.get_controls_allowed()
  assert not tx(native, steer) and not tx(native, acc)
  assert not rig.step()


def test_resume_withdrawal_immediately_revokes_native_permission(native):
  rig = Replay(safety=native, lateral=False)
  rig.step(cruise=1)
  for tick in range(68):
    frames = rig.step(control(resume=tick != 61), speed=0, resume=int(tick >= 60))
    if tick % 2:
      assert not frames
    else:
      frame, = frames
      assert bool(frame[1][6] & 0x40) == (tick == 60)
      if tick == 62:
        assert not tx(native, changed(frame, 6, 0x42))
      assert tx(native, frame)


@pytest.mark.parametrize("axis", ("lat", "long"))
def test_active_axis_drop_requires_new_ready(native, axis):
  rig = Replay(safety=native)
  for frame in rig.arm():
    assert tx(native, frame)
  for _ in range(20):
    for frame in rig.step():
      assert tx(native, frame)
  assert not rig.step(control(**{axis: False}))
  assert not native.get_controls_allowed() and not rig.step()
  steer, acc = rig.arm()
  assert tx(native, steer) and tx(native, acc)


@pytest.mark.parametrize("raw", (0, 1299, 2401, 4095))
def test_stock_acc_outside_review_envelope(native, raw):
  rig = Replay(safety=native)
  steer, acc = rig.arm()
  assert tx(native, steer) and tx(native, acc)
  assert not rig.step(accel=raw)
  assert not rig.state.canValid and rig.state.accFaulted
  assert not native.get_controls_allowed()
  assert not tx(native, acc) and not tx(native, steer)
  assert not rig.step()
  steer, acc = rig.arm()
  assert tx(native, steer) and tx(native, acc)


def test_mixed_message_rates_and_timer_checks(native):
  # Deliberately stagger the normal 10-100 Hz input streams. Only the
  # independent controls request and lateral cycle run at 100 Hz throughout.
  rig = Replay(safety=native)
  periods = {0x082: 2, 0x09D: 10, 0x09F: 2, 0x43F: 5, 0x220: 2, 0x44A: 10,
             0x202: 1, 0x215: 3, 0x217: 3, 0x228: 5, 0x24B: 2}
  seen = {0x249: 0, 0x220: 0}
  for tick in range(610):
    phase = 1 if tick < 10 else 2
    source = packets(cruise=phase)
    frames = [f for f in source if tick % periods.get(f.address, 100) == 0]
    candidates = rig.step(control(enabled=tick >= 10), frames=frames)
    if tick % 100 == 0:
      native.safety_tick()
    assert rig.state.canValid and not rig.state.canTimeout
    assert native.get_controls_allowed() == (phase == 2)
    for frame in candidates:
      assert tx(native, frame), (tick, frame)
      seen[frame[0]] += 1
  assert seen == {0x249: 600, 0x220: 300}


def test_new_arm_does_not_reuse_old_acc_or_resume(native):
  rig = Replay(safety=native, lateral=False)
  for _ in range(60):
    assert not rig.step(control(enabled=False), cruise=1, speed=0)
  assert not rig.step(control(enabled=False), cruise=1, speed=0, resume=1)
  stock = rig.ci.CS.gen2.stock_acc
  assert not rig.step(control(resume=True), speed=0, resume=1, omit=("ACC",))
  p = CANPacker("mazda_2019")
  assert not tx(native, acc_command(p, stock, 2000, True, False))
  frame, = rig.step(control(resume=True), speed=0, resume=1)
  assert frame[1][6] & 0x42 == 2
  assert tx(native, frame)


def test_late_first_axis_request_does_not_grant_control(native):
  rig = Replay(safety=native)
  rig.step(cruise=1)
  native.set_timer(rig.now // 1000 + 10_000)
  for msg in packets():
    native.safety_rx_hook(packet(msg))
  assert native.get_controls_allowed()
  native.set_timer(rig.now // 1000 + 40_001)
  native.safety_test_mazda_gen2_request(True, True, True, False)
  assert not native.get_controls_allowed()
  assert not tx(native, steering_command(CANPacker("mazda_2019"), 0, 0))


def test_rx_alone_cannot_sustain_expired_host_intent(native):
  rig = Replay(safety=native)
  steer, _ = rig.arm()
  assert tx(native, steer)
  for delta_us in (10_000, 20_000, 30_000, 30_001):
    native.set_timer(rig.now // 1000 + delta_us)
    for msg in packets():
      native.safety_rx_hook(packet(msg))
    assert native.get_controls_allowed() == (delta_us <= 30_000)
  native.safety_test_mazda_gen2_request(True, True, True, False)
  assert not native.get_controls_allowed()


def test_native_brake_bits_and_gas_independently(native):
  # Exercise the decoder even when a rejection and a valid brake edge
  # would both have inhibited a controller. Unrelated bits often toggle.
  Replay(safety=native)
  for raw in range(256):
    valid = (raw & 0x0C) in (4, 8)
    assert native.safety_rx_hook(packet((0x09F, bytes(7) + bytes([raw]), 0))) == valid
    if valid:
      assert native.get_brake_pressed_prev() == bool(raw & 8)
  assert native.safety_rx_hook(packet((0x09F, bytes(7) + b"\x04", 0)))
  for raw in range(256):
    assert native.safety_rx_hook(packet((0x43F, bytes(5) + bytes([raw, 0, 0]), 0)))
    assert native.get_brake_pressed_prev() == bool(raw & 4)
    for high, low in ((0, raw), (raw, 0)):
      assert native.safety_rx_hook(packet((0x202, bytes(4) + bytes([high, low, 0, 0]), 2)))
      assert native.get_gas_pressed_prev() == bool(high or low & 0xC0)


def test_native_stock_acc_rx_boundaries(native):
  # A disabled stock frame is valid evidence, never a longitudinal grant.
  # Include both sides of the split between bits 10 and 11 in the raw field.
  Replay(safety=native)
  p = CANPacker("mazda_2019")
  for enabled in (0, 1):
    for raw in (0, 1, 1299, 1300, 1301, 2000, 2047, 2048, 2399, 2400, 2401, 4095):
      stock = p.make_can_msg("ACC", 0, {"ACCEL_CMD": raw, "ACC_ENABLED": enabled})
      assert native.safety_rx_hook(packet(stock)) == (not enabled or 1300 <= raw <= 2400)
      assert not native.get_controls_allowed()


def test_native_ti_quality_for_each_cpu(native):
  Replay(safety=native)
  good = bytes(6) + b"\x33\x33"
  for cpu in range(4):
    for state in range(16):
      payload = bytearray(good)
      index, shift = 6 + cpu // 2, 4 * (cpu % 2)
      payload[index] ^= (3 ^ state) << shift
      assert native.safety_rx_hook(packet((0x24B, payload, 1))) == (state == 3)
    for bit in range(8):
      payload = bytearray(good)
      payload[2 + cpu] = 1 << bit
      assert not native.safety_rx_hook(packet((0x24B, payload, 1)))
      assert not native.get_controls_allowed()


def test_native_independent_speed_and_wheel_deadbands(native):
  Replay(safety=native)
  for speed in (0, 1, 9, 10, 11, 255, 256, 65535):
    speed_frame = bytes(4) + speed.to_bytes(2, "big") + bytes(2)
    assert native.safety_rx_hook(packet((0x217, speed_frame, 2)))
    assert native.get_vehicle_moving() == (speed > 10)
  assert native.safety_rx_hook(packet((0x217, bytes(8), 2)))
  for wheel in range(4):
    for delta in (-256, -11, -10, -1, 0, 1, 10, 11, 256):
      speeds = [10000] * 4
      speeds[wheel] += delta
      data = b"".join(v.to_bytes(2, "big") for v in speeds)
      assert native.safety_rx_hook(packet((0x215, data, 2)))
      assert native.get_vehicle_moving() == (abs(delta) > 10)


def test_native_drive_and_driver_override_boundaries(native):
  for gear in range(16):
    for other in (0, 0xE1):
      assert Replay(safety=native).arm()
      data = bytes(4) + bytes([(gear << 1) | other, 0, 0, 0])
      assert native.safety_rx_hook(packet((0x228, data, 2)))
      assert native.get_controls_allowed() == (1 <= gear <= 6)
  for torque in (-32768, -1401, -1400, -1, 0, 1, 1400, 1401, 32767):
    assert Replay(safety=native).arm()
    data = torque.to_bytes(2, "big", signed=True) + bytes(4) + b"\x33\x33"
    for _ in range(6):
      assert native.safety_rx_hook(packet((0x24B, data, 1)))
    assert native.get_torque_driver_min() == native.get_torque_driver_max() == torque
    assert native.get_controls_allowed() == (abs(torque) <= 1400)


def test_native_disabled_acc_cannot_borrow_high_acceleration_bit(native):
  rig = Replay(safety=native)
  steer, acc = rig.arm()
  p = CANPacker("mazda_2019")
  assert native.safety_rx_hook(packet(p.make_can_msg("ACC", 0, {"ACCEL_CMD": 2048, "ACC_ENABLED": 0})))
  assert not native.get_controls_allowed()
  assert not tx(native, steer) and not tx(native, acc)


def test_native_hold_resume_elapsed_time_boundaries(native):
  p = CANPacker("mazda_2019")
  # Keep sending the host request, even if the controller would refuse.
  # A held RES or a neighboring bit must not satisfy the physical edge.
  for edge, bit in ((49, 4), (50, 1), (50, 4)):
    rig = Replay(safety=native)
    rig.step(cruise=1)
    start = rig.now // 1000 + 10_000
    inputs = packets(omit=("CRZ_BTNS",), speed=0)
    stock = next(f.dat for f in inputs if f.address == 0x220)
    resume = acc_command(p, stock, 2050, False, True)
    for tick in range(101):
      native.set_timer(start + tick * 10_000)
      buttons = bytes([bit if tick >= edge else 0]) + bytes(7)
      assert native.safety_rx_hook(packet((0x09D, buttons, 0)))
      for msg in inputs:
        assert native.safety_rx_hook(packet(msg))
      native.safety_test_mazda_gen2_request(True, False, True, True)
      assert native.get_controls_allowed()
      if tick not in (0, 50, 80, 100):
        continue
      eligible = (edge, bit) == (50, 4) and 50 <= tick < 100
      if not eligible:
        hold = tick >= 50
        assert not tx(native, resume)
        assert not tx(native, acc_command(p, stock, 2001, hold, False))
        assert tx(native, acc_command(p, stock, 2000, hold, False))
      else:
        assert tx(native, resume)


def test_native_template_age_request_age_and_transport_flags(native):
  for elapsed in (20_000, 20_001, 30_000, 30_001):
    rig = Replay(safety=native)
    steer, acc = rig.arm()
    native.set_timer(rig.now // 1000 + elapsed)
    assert tx(native, steer) == (elapsed <= 30_000)
    assert tx(native, acc) == (elapsed <= 20_000)
  steer, acc = Replay(safety=native).arm()
  for msg in (steer, acc):
    for flag in ("extended", "fd", "returned", "rejected"):
      forged = packet(msg)
      setattr(forged[0], flag, 1)
      assert not native.safety_tx_hook(forged)
    assert tx(native, msg)


def test_native_stock_noncommand_bits_survive(native):
  # Bit zero in byte 6 is outside the hold and resume fields.
  rig = Replay(safety=native)
  rig.step(cruise=1)
  stock = next(f for f in packets() if f.address == 0x220)
  template = changed(stock, 6, 1 & ~stock.dat[6])
  assert template[1][6] & 1
  frames = [template if f.address == 0x220 else f for f in packets()]
  _, candidate = rig.step(frames=frames)
  assert candidate[1][6] & 1
  assert not tx(native, changed(candidate, 6, 1))
  assert tx(native, candidate)


def test_native_conflicting_traffic_revokes_permissions(native):
  for address, bus in ((0x101, 3), (0x249, 0), (0x249, 1), (0x24A, 1), (0x243, 2)):
    steer, acc = Replay(safety=native).arm()
    native.safety_rx_hook(packet((address, bytes(8), bus)))
    assert not native.get_controls_allowed()
    assert native.get_relay_malfunction() == (address == 0x249 and bus == 1)
    assert not tx(native, steer) and not tx(native, acc)


def test_native_wrong_source_drops_prior_sample(native):
  # Replaying clean engagement messages alone cannot restore corrupted input.
  for address in (0x082, 0x09D, 0x09F, 0x43F, 0x220, 0x24B, 0x202, 0x215, 0x217, 0x228):
    rig = Replay(safety=native)
    assert rig.arm()
    bus = next(f.src for f in packets() if f.address == address)
    native.safety_rx_hook(packet((address, bytes(8), (bus + 1) % 3)))
    assert not native.get_controls_allowed()
    for cruise in (1, 2):
      for frame in packets(cruise=cruise):
        if frame.address != address:
          native.safety_rx_hook(packet(frame))
      assert not native.get_controls_allowed()
