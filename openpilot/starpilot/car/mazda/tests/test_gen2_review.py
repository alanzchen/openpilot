"""Stable controllers, native candidate checking and the local rlog CLI."""
import bz2
import json
import subprocess
import sys
from random import Random

import pytest
import zstandard

from opendbc.car.mazda.discovery import GEN2_TI_LAYOUT
from opendbc.car.mazda.gen2controller import AccMode, Gen2Config, LongState
from opendbc.car.mazda.tests.gen2_fixture import Replay, control, decoded_acc, fingerprint, interface, packets
from opendbc.car.mazda.values import CAR
from opendbc.safety.tests.libsafety import libsafety_py
from openpilot.cereal import log, messaging
from openpilot.starpilot.car.mazda.review import Gen2Review
from openpilot.tools.replay.mazda_ti import events_from_file, prepare, replay

BOTH = Gen2Config(True, AccMode.STARPILOT)


@pytest.fixture(scope="module")
def native(tmp_path_factory):
  path = libsafety_py._build_libsafety(output_dir=tmp_path_factory.mktemp("mazda-replay"))
  lib = libsafety_py.ffi.dlopen(path)
  yield lib
  libsafety_py.ffi.dlclose(lib)


def signals(experimental=True):
  return {
    "selfdrive": log.SelfdriveState.new_message(enabled=True, active=True, experimentalMode=experimental),
    "params": log.VehicleParameters.new_message(valid=True, sensorValid=True, steerRatio=15.59, stiffnessFactor=1),
    "plan": log.LongitudinalPlan.new_message(aTarget=-1., shouldStop=False),
    "curvature": .001,
  }


def run(port, tick, cruise=2, request=None, **override):
  now = 1_000_000_000 + tick * 10_000_000
  # Deliberately contradictory recorded outputs. Both must be recomputed from targets.
  cc = request if request is not None else control(torque=1., accel=2.)
  return port.step(now, [(now, packets(cruise=cruise))], cc.as_reader(), **(signals() | override))


def recording(n=12, *, override=None):
  cp = messaging.new_message("carParams", valid=True, logMonoTime=900_000_000)
  cp.carParams = interface().CP
  yield cp.as_reader()
  for i in range(n + 1):
    now = 1_000_000_000 + i * 10_000_000
    batch = packets(cruise=1 if not i else 2)
    can = messaging.new_message("can", len(batch), valid=True, logMonoTime=now)
    for msg, (addr, data, bus) in zip(can.can, batch, strict=True):
      msg.address, msg.dat, msg.src = addr, data, bus
    yield can.as_reader()
    s = signals()
    for name, body in (("vehicleParameters", s["params"]), ("longitudinalPlan", s["plan"]),
                       ("selfdriveState", s["selfdrive"]), ("controlsState", log.ControlsState.new_message(desiredCurvature=s["curvature"])),
                       ("carControl", control(torque=1., accel=2.))):
      event = messaging.new_message(name, valid=True, logMonoTime=now)
      setattr(event, name, body)
      if override is None or override(i, event):
        yield event.as_reader()


def test_actual_stable_torque_and_longitudinal_controllers():
  port = Gen2Review(interface().CP.as_reader(), fingerprint(), BOTH)
  assert not run(port, 0, cruise=1)
  steer, acc = run(port, 1)
  assert port.last_command is not None
  assert port.last_command.actuators.torque < 0 and port.last_command.actuators.accel == pytest.approx(-1.001)
  assert int.from_bytes(steer[1][:2], "big", signed=True) == -45 and decoded_acc(acc[1]) == 1800
  plan = log.LongitudinalPlan.new_message(aTarget=1.2, shouldStop=True)
  for tick in range(2, 15):
    run(port, tick, plan=plan)
    assert port.last_command is not None
    assert port.last_command.actuators.longControlState == "stopping"
    assert port.last_command.actuators.accel <= 0
  assert not run(port, 15, request=control(enabled=False))
  assert port.longitudinal.long_control_state == LongState.off and port.longitudinal.pid.i == 0
  assert port.last_command is not None
  assert port.last_command.actuators.longControlState == "off"
  assert port.lateral.pid.i == 0 and not any(port.lateral.lat_accel_request_buffer)
  assert not run(port, 16)
  assert not run(port, 17, cruise=1)
  assert len(run(port, 18)) == 2


@pytest.mark.parametrize("bad", ("selfdrive", "plan", "params", "curvature", "nan", "sensor", "inactive", "cancel"))
def test_stale_or_invalid_input_requires_new_ready(bad):
  port = Gen2Review(interface().CP.as_reader(), fingerprint(), BOTH)
  assert not run(port, 0, cruise=1)
  assert len(run(port, 1)) == 2
  s = signals()
  if bad == "nan":
    s["plan"].aTarget = float("nan")
  elif bad == "sensor":
    s["params"].sensorValid = False
  elif bad == "inactive":
    s["selfdrive"].active = False
  elif bad == "cancel":
    s["request"] = control(cancel=True)
  else:
    s[bad] = None
  assert not run(port, 2, **s)
  assert not port.port.engaged and port.longitudinal.pid.i == 0
  assert not run(port, 3)


@pytest.mark.parametrize("mode", (AccMode.BLENDED, AccMode.STARPILOT))
def test_conditional_experimental_edge_resets_only_blended_pid(mode):
  port = Gen2Review(interface().CP.as_reader(), fingerprint(), Gen2Config(False, mode))
  off = signals(False)["selfdrive"]
  assert not run(port, 0, cruise=1, selfdrive=off)
  first, = run(port, 1, selfdrive=off)
  assert decoded_acc(first[1]) == (2000 if mode == AccMode.BLENDED else 1800)
  for tick in range(2, 11):
    run(port, tick, selfdrive=off)
  assert port.longitudinal.pid.i == pytest.approx(-.010)
  frame, = run(port, 11)
  if mode == AccMode.BLENDED:
    assert 1800 < decoded_acc(frame[1]) < 2000
    assert port.longitudinal.pid.i == pytest.approx(-.001)
  else:
    assert decoded_acc(frame[1]) < 1800
    assert port.longitudinal.pid.i == pytest.approx(-.011)
  run(port, 12)
  assert port.longitudinal.pid.i == pytest.approx(-.002 if mode == AccMode.BLENDED else -.012)


@pytest.mark.parametrize("variant", ("model", "source", "fw", "feedback", "dlc", "clock", "empty", "mixed"))
def test_recording_rejects_incompatible_evidence(variant):
  events = list(recording(1))
  cp, can = events[0].as_builder(), events[1].as_builder()
  if variant == "model":
    cp.carParams.carFingerprint = CAR.MAZDA_3
  elif variant == "source":
    cp.carParams.fingerprintSource = "fixed"
  elif variant == "fw":
    cp.carParams.carFw[0].fwVersion = b"other"
  elif variant == "feedback":
    next(m for m in can.can if m.address == 0x24B).src = 0
  elif variant == "dlc":
    next(m for m in can.can if m.address == 0x24B).dat = bytes(7)
  elif variant == "clock":
    can.logMonoTime += 20_000_000
  elif variant == "mixed":
    later = cp.as_reader().as_builder()
    later.logMonoTime += 1
    later.carParams.carVin = "other"
    events.append(later.as_reader())
  events[:2] = [cp.as_reader(), can.as_reader()]
  with pytest.raises(ValueError):
    prepare([] if variant == "empty" else events, BOTH)


@pytest.mark.parametrize("source,last", (("vehicleParameters", 26), ("selfdriveState", 11), ("controlsState", 4), ("longitudinalPlan", 11)))
def test_each_expired_cereal_input_revokes_both_axes(native, source, last):
  events = recording(32, override=lambda tick, event: event.which() != source or tick == 0 or tick > last)
  counts = replay(events, BOTH, native)
  assert counts["steering"] == last - 1 and counts["acc"] == last // 2 and not counts["rejected"]


@pytest.mark.parametrize("suffix", ("", ".bz2", ".zst"))
def test_local_log_formats(native, tmp_path, suffix):
  data = b"".join(e.as_builder().to_bytes() for e in recording())
  path = tmp_path / ("rlog" + suffix)
  path.write_bytes({"": lambda b: b, ".bz2": bz2.compress, ".zst": zstandard.compress}[suffix](data))
  counts = replay(events_from_file(path), BOTH, native)
  assert counts == {"cycles": 13, "inhibited": 1, "steering": 12, "acc": 6, "rejected": 0}
  inactive = replay(events_from_file(path), Gen2Config(), native)
  assert inactive == {"cycles": 13, "inhibited": 13, "steering": 0, "acc": 0, "rejected": 0}


@pytest.mark.parametrize("enabled", (False, True))
def test_cli_release_policy_counts_and_missing_coverage(tmp_path, enabled):
  path = tmp_path / "rlog.zst"
  data = b"".join(e.as_builder().to_bytes() for e in recording(12 if enabled else 0))
  path.write_bytes(zstandard.compress(data))
  result = subprocess.run([sys.executable, "-m", "openpilot.tools.replay.mazda_ti", str(path), "--lateral", "--longitudinal", "blended"],
                          capture_output=True, text=True, timeout=60)
  assert result.returncode == (0 if enabled else 1), result.stderr
  counts = json.loads(result.stdout)
  assert counts["steering"] == (12 if enabled else 0) and counts["acc"] == (6 if enabled else 0) and not counts["rejected"]


@pytest.mark.parametrize("config,steer,acc", ((Gen2Config(True), 12, 0), (Gen2Config(False, AccMode.STARPILOT), 0, 6),
                                              (Gen2Config(False, AccMode.BLENDED), 0, 6)))
def test_axis_selection_cannot_grant_the_other_axis(native, config, steer, acc):
  counts = replay(recording(), config, native)
  assert (counts["steering"], counts["acc"], counts["rejected"]) == (steer, acc, 0)


def test_recorded_actuator_and_safety_grants_do_not_propagate(native):
  events = list(recording())
  cp = events[0].as_builder()
  cp.carParams.passive = cp.carParams.dashcamOnly = False
  cp.carParams.openpilotLongitudinalControl = True
  cp.carParams.alternativeExperience = 32
  cp.carParams.safetyConfigs[0].safetyModel = "mazda"
  cp.carParams.safetyConfigs[0].safetyParam = 2
  events[0] = cp.as_reader()
  review, _ = prepare(events, BOTH)
  assert review.cp.passive and review.cp.dashcamOnly and not review.cp.openpilotLongitudinalControl
  assert review.cp.alternativeExperience == 0 and review.cp.safetyConfigs[0].safetyModel == "noOutput"
  disabled = replay(events, Gen2Config(), native)
  assert disabled["steering"] == disabled["acc"] == 0


@pytest.mark.parametrize("case", ("resume", "held", "no_request", "stop_plan", "withdraw"))
def test_stable_stop_and_physical_resume_through_native(native, case):
  review = Gen2Review(interface().CP.as_reader(), fingerprint(), Gen2Config(False, AccMode.STARPILOT))
  native.init_tests()
  assert native.safety_test_mazda_gen2_start()
  resumed, held = [], []
  for tick in range(-1, 121):
    now = 1_000_000_000 + tick * 10_000_000
    physical = tick >= (10 if case == "held" else 60)
    request = case != "no_request" and (case != "withdraw" or tick < 65)
    batch = packets(cruise=1 if tick == -1 else 2, speed=36 if tick == -1 else 0, resume=int(physical))
    native.set_timer(now // 1000)
    for addr, data, bus in batch:
      native.safety_rx_hook(libsafety_py.make_CANPacket(addr, bus, data))
    inputs = signals()
    inputs["plan"].shouldStop = (tick < 30 or case == "stop_plan")
    inputs["plan"].aTarget = .5
    frames = review.step(now, [(now, batch)], control(lat=False, resume=request).as_reader(), **inputs)
    cc = review.last_command
    assert cc is not None
    native.safety_test_mazda_gen2_request(cc.enabled, cc.latActive, cc.longActive, cc.cruiseControl.resume)
    if tick >= 0:
      assert review.ci.CS.out.standstill and review.ci.CS.out.cruiseState.standstill
    if tick % 2:
      assert not frames
      continue
    (addr, data, bus), = frames
    assert (addr, bus) == (0x220, 2)
    assert native.safety_tx_hook(libsafety_py.make_CANPacket(addr, bus, data))
    if data[6] & 0x40:
      resumed.append(tick)
      assert cc.actuators.longControlState == LongState.pid
    else:
      assert decoded_acc(data) <= 2000
    if data[6] & 2:
      held.append(tick)
  expected = list(range(60, 110, 2)) if case == "resume" else list(range(60, 65, 2)) if case == "withdraw" else []
  assert resumed == expected
  assert held == [t for t in range(50, 121, 2) if t not in expected]



def test_permuted_packets_and_jitter_against_native(native):
  rng = Random(201903)
  for kind in ("one_ready", "two_ready", "stock_late", "jitter"):
    outcomes = set()
    for _ in range(30):
      rig = Replay(safety=native)
      for step in range(1 if kind == "one_ready" else 2):
        batch = packets(cruise=1, enabled=int(kind != "stock_late"))
        rng.shuffle(batch)
        order = [(f.src, f.address) for f in batch]
        ready = step > 0 or GEN2_TI_LAYOUT <= set(order[:order.index((0, 0x44A)) + 1])
        assert not rig.step(control(enabled=False), frames=batch)
        assert rig.port.ready == ready
      for tick in range(80 if kind == "jitter" else 2):
        batch = packets(driver=rng.randint(-1100, 1100))
        rng.shuffle(batch)
        delta = rng.randint(8_500_000, 11_500_000) if kind == "jitter" else 10_000_000
        frames = rig.step(control(torque=rng.uniform(-1, 1), accel=rng.uniform(-3.5, 2.0)), frames=batch, delta=delta)
        if tick == 0:
          order = [f.address for f in batch]
          expected = ready and (kind != "stock_late" or order.index(0x220) < order.index(0x44A))
          assert len(frames) == (2 if expected else 0)
          outcomes.add(expected)
          if not expected:
            assert not rig.step()
            break
        for addr, data, bus in frames:
          assert native.safety_tx_hook(libsafety_py.make_CANPacket(addr, bus, data))
    if kind == "stock_late":
      assert outcomes == {False, True}
    elif kind in ("two_ready", "jitter"):
      assert outcomes == {True}
