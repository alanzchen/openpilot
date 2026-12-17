"""Mazda3 Gen2 identification, feedback, command generation and no-output boundary."""
import hashlib
import math
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from opendbc.can import CANPacker
from opendbc.car import Bus, structs
from opendbc.car.can_definitions import CanData
from opendbc.car.car_helpers import get_car
from opendbc.car.fw_versions import match_fw_to_car
from opendbc.car.mazda.discovery import GEN2_TI_LAYOUT, normal_bus0_topology
from opendbc.car.mazda.gen2can import acc_command, steering_command
from opendbc.car.mazda.gen2controller import AccMode, Gen2Config, eligible
from opendbc.car.mazda.interface import CarInterface
from opendbc.car.mazda.stock_aol import qualified
from opendbc.car.mazda.tests.gen2_fixture import Replay, control, decoded_acc, fingerprint, firmware, interface, packets
from opendbc.car.mazda.values import CAR, MazdaFlags
from opendbc.car.vin import VIN_UNKNOWN


def reject_send(frames):
  raise AssertionError(f"unexpected send {frames}")


def test_discovery_from_raw_can_and_recorded_firmware(monkeypatch):
  for key in ("FINGERPRINT", "SKIP_FW_QUERY", "DISABLE_FW_CACHE"):
    monkeypatch.delenv(key, raising=False)
  frames, mux = packets(), []
  assert normal_bus0_topology([frames])
  with patch("opendbc.car.car_helpers.get_vin", return_value=(-1, -1, VIN_UNKNOWN)) as vin, \
       patch("opendbc.car.car_helpers.get_fw_versions", return_value=firmware()) as query, \
       patch("opendbc.car.car_helpers.time.sleep"):
    ci = get_car(lambda wait_for_one=False: [frames], reject_send, mux.append, True, False)
  assert vin.call_args.args[2] == (0,)
  assert query.call_args.kwargs == {"query_brand": "mazda", "normal_bus_only": True}
  assert mux and not any(mux)
  assert eligible(ci.CP) and not qualified(ci.CP)
  assert ci.CP.carFingerprint == CAR.MAZDA_3_2019
  assert ci.CP.fingerprintSource == structs.CarParams.FingerprintSource.fw
  assert len(Replay(ci).arm()) == 2


@pytest.mark.parametrize("index", range(6))
@pytest.mark.parametrize("defect", ("missing", "changed", "conflict", "logging", "brand"))
def test_firmware_requires_unambiguous_recorded_set(index, defect):
  fw = firmware()
  assert match_fw_to_car(fw, VIN_UNKNOWN, log=False) == (True, {CAR.MAZDA_3_2019})
  if defect == "missing":
    del fw[index]
  elif defect == "changed":
    fw[index].fwVersion = b"UNKNOWN".ljust(24, b"\x00")
  elif defect == "conflict":
    fw.append(firmware()[index])
    fw[-1].fwVersion = b"CONFLICT"
  elif defect == "logging":
    fw[index].logging = True
  else:
    fw[index].brand = "mock"
  assert CAR.MAZDA_3_2019 not in match_fw_to_car(fw, VIN_UNKNOWN, log=False)[1]
  assert not eligible(interface(fw=fw).CP)


@pytest.mark.parametrize("key", sorted(GEN2_TI_LAYOUT))
@pytest.mark.parametrize("defect", ("missing", "echo", "dlc", "bus"))
def test_no_interceptor_assumption_from_partial_layout(key, defect):
  fp = fingerprint()
  bus, addr = key
  del fp[bus][addr]
  if defect == "echo":
    fp[bus + 128] = {addr: 8}
  elif defect == "dlc":
    fp[bus][addr] = 7
  elif defect == "bus":
    fp[(bus + 1) % 3][addr] = 8
  ci = interface(fp=fp)
  assert ci.CP.flags == MazdaFlags.GEN2
  assert not Replay(ci).arm()


@pytest.mark.parametrize("bus,addr", ((0, 0x24B), (2, 0x24B), (1, 0x24A), (1, 0x249), (2, 0x220), (2, 0x243), (4, 0x101)))
def test_conflicting_topology(bus, addr):
  fp = fingerprint()
  fp[bus][addr] = 8
  assert not Replay(interface(fp=fp)).arm()


@pytest.mark.parametrize("variant", ({"source": "fixed"}, {"source": "can"}, {"fuzzy": True}, {"release": True}, {"docs": True},
                                     {"fp": {}}, {"fw": []}))
def test_unqualified_config_cannot_generate_candidates(variant):
  ci = interface(**variant)
  assert not eligible(ci.CP)
  assert not Replay(ci).arm()


@pytest.mark.parametrize("alpha", (False, True))
@pytest.mark.parametrize("release", (False, True))
def test_no_output_unchanged_even_with_settings_or_direct_apply(alpha, release):
  ci = interface(alpha=alpha, release=release)
  cp = ci.CP
  assert cp.dashcamOnly and cp.passive and not cp.pcmCruise and not cp.openpilotLongitudinalControl
  assert not cp.alphaLongitudinalAvailable and not cp.deprecated.enableBsm and not qualified(cp)
  assert [(s.safetyModel.raw, s.safetyParam) for s in cp.safetyConfigs] == [(structs.CarParams.SafetyModel.noOutput, 0)]
  ci.update([])
  actuators, frames = ci.apply(control(cancel=True, resume=True).as_reader(), 1)
  assert not frames and not ci.CC.gen2.candidates and actuators.accel == actuators.torque == 0
  cp.passive = False
  cp.openpilotLongitudinalControl = True
  cp.safetyConfigs[0].safetyModel = "mazda"
  assert not Replay(ci).arm()


def test_controller_disabled_without_explicit_review_configuration():
  ci = interface()
  for i, cruise in enumerate((1, 2, 2), 1):
    ci.update([(i * 10_000_000, packets(cruise=cruise))])
    assert not ci.apply(control().as_reader(), i * 10_000_000)[1]
    assert not ci.CC.gen2.candidates


def test_donor_dbc_and_wire_vectors():
  data = (Path(__file__).resolve().parents[3] / "dbc/mazda_2019.dbc").read_bytes()
  blob = b"blob " + str(len(data)).encode() + b"\x00" + data
  assert hashlib.sha1(blob, usedforsecurity=False).hexdigest() == "c683af6cb7ea968c4abdcb5c5dfbebaf8c1aaabb"
  p = CANPacker("mazda_2019")
  assert steering_command(p, -45, 0) == (0x249, bytes.fromhex("ff d3 27 10 00 00 00 5c"), 1)
  assert steering_command(p, 45, 255) == (0x249, bytes.fromhex("00 2d 27 10 00 00 ff b6"), 1)
  assert p.make_can_msg("ACC", 0, {"ACCEL_CMD": 2000, "ACC_ENABLED": 1}) == (0x220, bytes.fromhex("00 00 04 fa 00 00 00 28"), 0)
  # Undocumented bits are passed through, including the entire second byte.
  stock = bytes.fromhex("d1 5a fe 87 3f b0 bd 86")
  for raw in (1300, 1799, 2000, 2048, 2400):
    for hold, resume in ((False, False), (True, False), (False, True)):
      addr, result, bus = acc_command(p, stock, raw, hold, resume)
      assert (addr, bus) == (0x220, 2) and decoded_acc(result) == raw
      assert result[6] & 0x42 == (hold << 1) | (resume << 6)
      assert result[7] == (sum(result[:7]) + 0x2A) % 256
      for orig, edited, mask in zip(stock[:7], result[:7], (0, 0, 1, 255, 224, 0, 66), strict=True):
        assert (orig ^ edited) & ~mask == 0


def test_full_donor_encoding_digests():
  # Golden payload streams from 59b8fe1 mazdacan.py and CANPacker, in the
  # exact order below. Preserve them independently of future codec changes.
  p = CANPacker("mazda_2019")
  steer, acc = hashlib.sha256(), hashlib.sha256()
  for index, torque in enumerate(range(-8000, 8001)):
    steer.update(steering_command(p, torque, index & 255)[1])
  stock = bytes.fromhex("70 00 04 fa 00 40 00 d8")
  for raw in range(1300, 2401):
    for hold, resume in ((False, False), (True, False), (False, True)):
      acc.update(acc_command(p, stock, raw, hold, resume)[1])
  assert steer.hexdigest() == "51df9b0a5c6aa37881fe2ee7e25bbc4b6fa5a2df6fe301e254e0b29fb653909a"
  assert acc.hexdigest() == "eb0b4d87a60a78f7f5343c6178a828433d4c736288bccb60f6c37796b1287108"


def test_donor_torque_curve_and_current_interface():
  ci = interface()
  tune = ci.CP.lateralTuning.torque
  forward, inverse = ci.torque_from_lateral_accel(), ci.lateral_accel_from_torque()
  assert (tune.latAccelFactor, tune.friction, ci.CP.maxLateralAccel) == pytest.approx((1.45, .33, 3.))
  assert ci.CP.steerActuatorDelay == pytest.approx(.5)
  assert ci.CP.longitudinalActuatorDelay == pytest.approx(.35)
  assert list(ci.CP.longitudinalTuning.kiV) == pytest.approx([.1, .1])
  assert ci.CP.centerToFront / ci.CP.wheelbase == pytest.approx(.38)
  for accel in np.arange(-7.99, 8., .01):
    expected = math.copysign(1 / (1 + math.exp(-abs(4.6 * accel))) - .5, accel) * .6 + accel * .134
    assert forward(accel, tune) == pytest.approx(expected, abs=1e-11)
    assert inverse(expected, tune) == pytest.approx(accel, abs=1e-11)
  stock = CarInterface(CarInterface.get_non_essential_params(CAR.MAZDA_3))
  assert stock.torque_from_lateral_accel() == stock.torque_from_lateral_accel_linear


@pytest.mark.parametrize("imperial", (0, 1))
def test_three_bus_state_feedback_and_button_events(imperial):
  ci = interface()
  state = ci.update([(100_000_000, packets(imperial=imperial, driver=-1401, gas=20, fast=1, resume=1))])
  assert state.canValid and not state.canTimeout and not state.steerFaultTemporary
  assert state.gasPressed and state.brakePressed and state.vehicleSensorsInvalid
  assert state.steeringPressed and state.steeringTorque == -1401
  assert state.steeringAngleDeg == 12 and state.steeringRateDeg == pytest.approx(-3)
  assert state.gearShifter == structs.CarState.GearShifter.drive and state.leftBlinker and not state.rightBlinker
  assert state.vEgoRaw == pytest.approx(10.) and not state.standstill
  assert state.cruiseState.available and state.cruiseState.enabled
  assert state.cruiseState.speed == pytest.approx(60 * (.44704 if imperial else 1 / 3.6))
  assert [(str(e.type), e.pressed) for e in state.buttonEvents] == [("resumeCruise", True)]
  state = ci.update([(110_000_000, packets(speed=0, slow=1, cancel=1))])
  assert state.brakePressed and state.standstill and state.cruiseState.standstill
  assert {(str(e.type), e.pressed) for e in state.buttonEvents} == {("resumeCruise", False), ("cancel", True)}
  assert ci.CS.dashboard_stop_sign is None


@pytest.mark.parametrize("cpu", range(4))
@pytest.mark.parametrize("field,value", (("STATE", 0), ("STATE", 1), ("STATE", 2), ("STATE", 15), ("VIOL", 1), ("VIOL", 255)))
def test_each_ti_cpu_fault_inhibits_and_requires_a_new_edge(cpu, field, value):
  rig = Replay()
  assert len(rig.arm()) == 2
  assert not rig.step(cpu={f"CPU_{cpu}_{field}": value})
  assert rig.state.steerFaultTemporary
  assert not rig.step()
  assert len(rig.arm()) == 2


@pytest.mark.parametrize("fault", ({"fast": 1}, {"slow": 1}, {"gas": 1}, {"gear": 12}, {"gear": 11}, {"gear": 13},
                                   {"driver": 1401}, {"driver": -1401}, {"cancel": 1}, {"enabled": 0},
                                   {"cruise": 0}, {"cruise": 3}, {"cruise": 4}, {"cruise": 5}, {"cruise": 6}, {"cruise": 7}))
def test_driver_or_vehicle_revocation_requires_clean_reengagement(fault):
  rig = Replay()
  assert not rig.step()
  assert len(rig.arm()) == 2
  assert not rig.step(**fault)
  assert not rig.step()
  assert len(rig.arm()) == 2


@pytest.mark.parametrize("control_fault", ({"enabled": False}, {"cancel": True}, {"override": True},
                                           {"torque": float("nan")}, {"accel": float("inf")}))
def test_command_revocation(control_fault):
  rig = Replay()
  assert rig.arm()
  assert not rig.step(control(**control_fault))
  assert not rig.step()
  assert rig.arm()


@pytest.mark.parametrize("failure", ("missing", "wrong_bus", "echo", "short", "long", "bad_checksum", "backwards", "gap"))
def test_bad_traffic_and_lost_time(failure):
  rig = Replay()
  assert rig.arm()
  frames, delta = packets(), 10_000_000
  if failure in ("wrong_bus", "echo", "missing"):
    frames = packets(omit=("TI_FEEDBACK",))
    if failure != "missing":
      frames.append((0x24B, bytes(8), 129 if failure == "echo" else 2))
    for _ in range(6):
      rig.step(frames=frames)
  elif failure in ("short", "long"):
    frames.append((0x24B, bytes(7 if failure == "short" else 12), 1))
  elif failure == "bad_checksum":
    frames.append((0x220, bytes(8), 0))
  elif failure == "backwards":
    delta = -1
  else:
    delta = 31_000_000
  assert not rig.step(frames=frames, delta=delta)
  assert not rig.step()
  if failure == "missing":
    assert not rig.step(frames=[])
  assert rig.arm()


def test_precise_review_timing_and_unmodified_stock():
  rig = Replay()
  rig.step(cruise=1)
  seen, acc_seen = [], []
  for i in range(400):
    for addr, data, bus in rig.step(control(torque=1 if i < 200 else -1)):
      if addr == 0x249:
        assert bus == 1 and data[6] == i % 256 and data[7] == (sum(data[:7]) + 0x53) % 256
        seen.append(int.from_bytes(data[:2], "big", signed=True))
      else:
        assert (addr, bus) == (0x220, 2) and decoded_acc(data) == 1800
        assert not data[6] & 0x42
        acc_seen.append(i)
        assert decoded_acc(rig.ci.CS.gen2.stock_acc) == 2000
  assert len(seen) == 400 and acc_seen == list(range(0, 400, 2))
  assert seen[:3] == [45, 90, 135] and max(seen) == 8000 and seen[200] == 7920
  assert not rig.step(control(lat=False, long=False))
  assert rig.port.filtered_acc is None


def test_longitudinal_selection_filter_reset_and_limits():
  rig = Replay(mode=AccMode.BLENDED, lateral=False)
  assert not rig.arm()  # no mode received
  rig.port.experimental = False
  frame, = rig.step(accel=2100)
  assert decoded_acc(frame[1]) == 2100
  rig.port.experimental = True
  assert not rig.step()
  frame, = rig.step()
  assert 1800 < decoded_acc(frame[1]) < 2100
  assert not rig.step(control(long=False))
  assert not rig.step() and not rig.port.engaged
  assert not rig.step(cruise=1)
  frame, = rig.step(control(accel=-20))
  assert decoded_acc(frame[1]) == 1300
  assert not rig.step(control(phase="off"))
  assert not rig.step() and not rig.port.engaged
  assert not rig.step(cruise=1)
  frame, = rig.step(control(accel=20))
  assert decoded_acc(frame[1]) == 2400
  rig.port.configure(Gen2Config(True, AccMode.OFF))
  assert not rig.step()
  steer, = rig.arm()
  assert steer[0] == 0x249


def test_hold_delay_expiration_and_physical_resume_only():
  rig = Replay(lateral=False)
  rig.step(cruise=1)
  for tick in range(651):
    frames = rig.step(control(accel=1., resume=True), speed=0)
    if tick % 2:
      assert not frames
      continue
    (_, data, _), = frames
    assert bool(data[6] & 2) == (50 <= tick < 600)
    assert not data[6] & 0x40 and decoded_acc(data) == 2000
  for tick in range(52):
    frames = rig.step(control(accel=.5, resume=True), speed=0, resume=1)
    if frames:
      assert bool(frames[0][1][6] & 0x40) == (tick < 50)
      assert not frames[0][1][6] & 2
  assert not rig.step(control(enabled=False), speed=0)
  assert not rig.step(speed=0)


@pytest.mark.parametrize("forced", (False, True))
def test_cached_or_forced_identity_never_grants_review_candidates(monkeypatch, forced):
  for key in ("FINGERPRINT", "SKIP_FW_QUERY", "DISABLE_FW_CACHE"):
    monkeypatch.delenv(key, raising=False)
  monkeypatch.setenv("REPLAY", "1")
  cache = interface().CP.as_reader()
  frames = packets()
  with patch("opendbc.car.car_helpers.get_vin", return_value=(-1, -1, VIN_UNKNOWN)), \
       patch("opendbc.car.car_helpers.get_fw_versions", return_value=firmware()) as query:
    ci = get_car(lambda wait_for_one=False: [frames], reject_send, lambda enabled: None, True, False,
                 cached_params=None if forced else cache, forced_candidate=CAR.MAZDA_3_2019 if forced else None)
  assert query.called == forced
  assert ci.CP.carFingerprint == CAR.MAZDA_3_2019 and ci.CP.flags == MazdaFlags.GEN2
  assert not Replay(ci).arm()


@pytest.mark.parametrize("mutation", ("missing", "wrong_bus", "wrong_ecu", "conflict", "pcm", "auto_resume"))
def test_evidence_revalidated_at_apply(mutation):
  ci = interface()
  assert eligible(ci.CP)
  if mutation == "missing":
    ci.CP.carFw = []
  elif mutation == "wrong_bus":
    ci.CP.carFw[1].bus = 1
  elif mutation == "wrong_ecu":
    ci.CP.carFw[2].ecu = "eps"
  elif mutation == "conflict":
    ci.CP.carFw = [*firmware(), firmware()[0]]
    ci.CP.carFw[6].fwVersion = b"conflict"
  elif mutation == "pcm":
    ci.CP.pcmCruise = True
  else:
    ci.CP.autoResumeSng = True
  assert not eligible(ci.CP)
  assert not Replay(ci).arm()


@pytest.mark.parametrize("bus,addr", sorted(GEN2_TI_LAYOUT))
def test_duplicate_on_wrong_bus_invalidates_detection_and_cached_sample(bus, addr):
  wrong_bus = (bus + 1) % 3
  fp = fingerprint()
  fp[wrong_bus][addr] = 8
  assert not eligible(interface(fp=fp).CP)
  rig = Replay()
  assert rig.arm()
  assert not rig.step(extra=((addr, bytes(8), wrong_bus),))
  assert not rig.state.canValid
  assert not rig.step(frames=[frame for frame in packets(cruise=1) if frame.address != addr])
  assert not rig.state.canValid
  assert not rig.step()
  assert len(rig.arm()) == 2


@pytest.mark.parametrize("failure", ({"gas": 1}, {"fast": 1}, {"slow": 1}, {"driver": -1401}, {"driver": 1401},
                                     {"cpu": {"CPU_0_VIOL": 1}}, {"cpu": {"CPU_1_STATE": 2}}, {"gear": 12},
                                     {"cancel": 1}, {"enabled": 0}, {"cruise": 0}))
@pytest.mark.parametrize("same_stamp", (False, True))
def test_transient_fault_not_hidden_by_last_sample(failure, same_stamp):
  rig = Replay()
  assert rig.arm()
  now = rig.now + 10_000_000
  first, second = packets(**failure), packets()
  batch = [(now, first + second)] if same_stamp else [(now - 5_000_000, first), (now, second)]
  state = rig.ci.update(batch)
  assert not state.canValid
  assert not rig.ci.apply(control().as_reader(), now)[1] and not rig.port.candidates
  rig.now = now
  assert not rig.step()
  assert len(rig.arm()) == 2


def test_no_lateral_reentry_or_resume_after_request_withdrawal():
  rig = Replay()
  assert rig.arm()
  assert not rig.step(control(lat=False))
  assert not rig.step()
  assert len(rig.arm()) == 2
  for tick in range(70):
    frames = rig.step(control(resume=tick != 63), speed=0, resume=int(46 <= tick < 56 or tick >= 60))
    for addr, data, _ in frames:
      if addr == 0x220:
        assert bool(data[6] & 0x40) == (60 <= tick < 63)


def test_auxiliary_hall_and_output_diagnostics_cannot_substitute_primary_ti():
  p = CANPacker("mazda_2019")
  hall = p.make_can_msg("TI_FEEDBACK2", 1, {"HALL2": -100, "HALL3": 200, "HALL4": -300, "CTR": 119})
  out = p.make_can_msg("TI_FEEDBACK3", 1, {"OUT1": 270, "OUT2": -1, "OUT3": 35, "OUT4": -52})
  rig = Replay()
  assert not rig.step(cruise=1, omit=("TI_FEEDBACK",), extra=(hall, out))
  assert not rig.state.canValid and rig.state.steerFaultTemporary
  body = rig.ci.can_parsers[Bus.body]
  assert [body.vl["TI_FEEDBACK2"][key] for key in ("HALL2", "HALL3", "HALL4", "CTR")] == [-100, 200, -300, 119]
  assert [body.vl["TI_FEEDBACK3"][f"OUT{i}"] for i in range(1, 5)] == [270, -1, 35, -52]
  assert not rig.step(extra=(hall, out))
  assert len(rig.arm(extra=(hall, out))) == 2
  for _ in range(7):
    rig.step(omit=("TI_FEEDBACK",), extra=(hall, out))
  assert not rig.port.candidates and rig.state.steerFaultTemporary


@pytest.mark.parametrize("lateral,longitudinal", ((1, AccMode.OFF), (False, "blended"), (True, True)))
def test_ambiguous_config_is_rejected(lateral, longitudinal):
  ci = interface()
  config = Gen2Config(lateral, longitudinal)
  with pytest.raises(ValueError):
    ci.CC.gen2.configure(config)
  assert ci.CC.gen2.config == Gen2Config()


@pytest.mark.parametrize("source", sorted(GEN2_TI_LAYOUT - {(0, 0x44A)}))
def test_cruise_never_borrows_later_evidence_in_same_batch(source):
  rig = Replay()
  initial = packets(cruise=1)
  initial.sort(key=lambda f: (f.src, f.address) == source)
  assert not rig.step(frames=initial)
  assert rig.state.canValid and rig.state.cruiseState.available
  assert not rig.port.ready and not rig.step() and not rig.step()
  assert len(rig.arm()) == 2


@pytest.mark.parametrize("failure", ({"fast": 1, "slow": 1}, {"driver": 1401}, {"cancel": 1}, {"gas": 1}, {"gear": 12}))
def test_recovery_must_precede_new_ready(failure):
  rig = Replay()
  assert rig.arm()
  assert not rig.step(**failure)
  recovery = packets(cruise=1)
  recovery.sort(key=lambda f: f.address != 0x44A)
  assert not rig.step(frames=recovery)
  assert not rig.port.ready and not rig.step()
  assert len(rig.arm()) == 2


def test_stock_acc_must_already_be_enabled_at_cruise_edge():
  rig = Replay()
  assert not rig.step(cruise=1, enabled=0)
  assert rig.port.ready
  enabled = packets()
  enabled.sort(key=lambda f: f.address == 0x220)
  assert not rig.step(frames=enabled)
  assert rig.state.canValid and not rig.port.engaged and not rig.step()
  assert len(rig.arm()) == 2


@pytest.mark.parametrize("bus,addr", sorted(GEN2_TI_LAYOUT))
def test_discovery_cannot_overwrite_bad_length(monkeypatch, bus, addr):
  for key in ("FINGERPRINT", "SKIP_FW_QUERY", "DISABLE_FW_CACHE"):
    monkeypatch.delenv(key, raising=False)
  clean = packets()
  remaining = [CanData(addr, bytes(7), bus)]

  def receive(wait_for_one=False):
    # A malformed copy is immediately followed by the proper 8-byte copy.
    if wait_for_one and not query.call_count:
      return [clean]
    if wait_for_one and remaining:
      return [[remaining.pop(), *clean]]
    return [clean]

  with patch("opendbc.car.car_helpers.get_vin", return_value=(-1, -1, VIN_UNKNOWN)), \
       patch("opendbc.car.car_helpers.get_fw_versions", return_value=firmware()) as query, \
       patch("opendbc.car.car_helpers.time.sleep"):
    ci = get_car(receive, reject_send, lambda _: None, True, False)
  assert query.called and not remaining
  assert ci.CP.carFingerprint == CAR.MAZDA_3_2019 and ci.CP.flags == MazdaFlags.GEN2
  assert not Replay(ci).arm()


@pytest.mark.parametrize("bad", (CanData(0x24B, bytes(7), 1), CanData(0x249, bytes(8), 1), CanData(0x24B, bytes(8), 0)))
def test_discovery_conflict_survives_normal_bus_probe(monkeypatch, bad):
  for key in ("FINGERPRINT", "SKIP_FW_QUERY", "DISABLE_FW_CACHE"):
    monkeypatch.delenv(key, raising=False)
  clean = packets()
  with patch("opendbc.car.car_helpers.get_vin", return_value=(-1, -1, VIN_UNKNOWN)), \
       patch("opendbc.car.car_helpers.get_fw_versions", return_value=firmware()) as query, \
       patch("opendbc.car.car_helpers.time.sleep"):
    ci = get_car(lambda wait_for_one=False: [clean if query.called else [bad, *clean]], reject_send, lambda _: None, True, False)
  assert query.called and ci.CP.flags == MazdaFlags.GEN2
  assert not Replay(ci).arm()


@pytest.mark.parametrize("brand", ("mazda", "volvo"))
def test_shared_probe_receives_before_variant_allocation(monkeypatch, brand):
  from opendbc.car.ford.discovery import normal_bus_query_brand
  from opendbc.car.hyundai import discovery
  from opendbc.car.volvo.discovery import V60_BUS_LAYOUT, v60_bus_topology

  # Simulate a collection pause while expanding the HKG variant table.
  # The common probe must retain the first complete packet and make no
  # additional blocking read once the original time budget has expired.
  now = [0.]
  batches = []

  class SlowLayouts(tuple):
    def __iter__(self):
      now[0] += .128
      return super().__iter__()

  def clock():
    return now[0]

  def receive(wait_for_one=False):
    assert wait_for_one and not batches and now[0] == 0.
    rows = packets() if brand == "mazda" else [CanData(addr, bytes(size), bus) for (bus, addr), size in V60_BUS_LAYOUT.items()]
    batches.append(rows)
    return [rows]

  def probe(reader):
    return discovery.normal_bus_topology(reader, clock=clock)

  monkeypatch.setattr(discovery, "CANFD_VARIANT_LAYOUTS", SlowLayouts(discovery.CANFD_VARIANT_LAYOUTS))
  result = normal_bus_query_brand(receive, probe, volvo_probe=v60_bus_topology, clock=clock)
  assert len(batches) == 1 and now[0] == .128
  assert result == ("volvo" if brand == "volvo" else None)
  assert normal_bus0_topology(batches) == (brand == "mazda")
