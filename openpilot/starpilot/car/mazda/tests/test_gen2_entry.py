"""Run the tici process entry points on a host with bounded service loops and simulated transport."""
import gc
import os
from types import SimpleNamespace
from unittest import SkipTest
from uuid import uuid4

import pytest

from opendbc.car import car_helpers, structs
from opendbc.car.mazda.gen2controller import eligible
from opendbc.car.mazda.tests.gen2_fixture import control, firmware, packets
from opendbc.car.mazda.values import CAR
from opendbc.car.vin import VIN_UNKNOWN


@pytest.mark.parametrize("release,aol", ((False, True), (True, True), (False, False)))
def test_card_get_car_publication_and_controls(monkeypatch, release, aol):
  from openpilot.cereal import messaging
  from openpilot.common.hardware import HARDWARE, PC
  from openpilot.common.params import Params
  from openpilot.common.prefix import OpenpilotPrefix
  from openpilot.selfdrive.car import card as card_module
  from openpilot.selfdrive.controls import controlsd
  from openpilot.selfdrive.pandad import can_list_to_can_capnp
  from openpilot.starpilot.car.mazda.aol import policy_for
  from openpilot.starpilot.lateral.tests.test_lane_runtime import feed

  if not PC:
    raise SkipTest("host replay only")
  for key in ("FINGERPRINT", "SKIP_FW_QUERY", "DISABLE_FW_CACHE"):
    monkeypatch.delenv(key, raising=False)
  monkeypatch.setenv("SIMULATION", "1")
  monkeypatch.setenv("REPLAY", "1")
  monkeypatch.setenv("AOL_REPLAY_RUNTIME", "1")
  monkeypatch.setenv("SP_HOST_RUNTIME", "1")
  monkeypatch.setenv("SP_REPLAY_DEVICE_TYPE", "tici")
  with OpenpilotPrefix("replay-mazda-" + uuid4().hex[:12]), monkeypatch.context() as transport:
    assert HARDWARE.get_device_type() == "tici"
    saved = Params()
    for key, value in (("OpenpilotEnabledToggle", True), ("AlwaysOnLateral", aol),
                       ("AlphaLongitudinalEnabled", True), ("IsReleaseBranch", release)):
      saved.put_bool(key, value, block=True)
    initial = packets(cruise=1)
    selector, queries = [], []

    def query(*args, **kwargs):
      queries.append(kwargs)
      return firmware()

    def reject(frames):
      raise AssertionError(f"Unexpected CAN TX {frames}")

    transport.setattr(card_module, "can_comm_callbacks", lambda *args: (lambda **kwargs: [initial], reject))
    transport.setattr(card_module, "obd_callback", lambda params: selector.append)
    transport.setattr(messaging, "recv_one_retry", lambda socket: messaging.new_message("can", 1))
    transport.setattr(car_helpers, "get_vin", lambda *args: (-1, -1, VIN_UNKNOWN))
    transport.setattr(car_helpers, "get_fw_versions", query)
    # Run the actual service constructors and cleanup without changing the
    # host scheduler or starting an unbounded worker.
    completed, affinity = [], []
    transport.setattr(card_module, "config_realtime_process", lambda *_: None)
    transport.setattr(controlsd, "config_realtime_process", lambda *_: None)
    transport.setattr(controlsd, "set_core_affinity", affinity.append)
    transport.setattr(controlsd, "os", SimpleNamespace(environ=os.environ, getenv=os.getenv, SCHED_OTHER=0, PRIO_PROCESS=0,
                                                       sched_param=int, sched_setscheduler=lambda *_: None, setpriority=lambda *_: None))

    def run_card(card):
      assert queries == [{"query_brand": "mazda", "normal_bus_only": True}]
      assert selector and not any(selector)
      cp = card.CP
      assert cp.carFingerprint == CAR.MAZDA_3_2019 and cp.fingerprintSource == structs.CarParams.FingerprintSource.fw
      assert cp.passive and cp.dashcamOnly and not cp.openpilotLongitudinalControl and not cp.autoResumeSng
      assert cp.alternativeExperience == 0 and not card.aol_qualified and not policy_for(cp).runtime_supported
      assert len(cp.safetyConfigs) == 1 and cp.safetyConfigs[0].safetyModel == structs.CarParams.SafetyModel.noOutput
      assert eligible(cp) == (not release)
      with structs.CarParams.from_bytes(saved.get("CarParams")) as published:
        assert published.to_dict() == cp.to_dict()

      def run_controls(controls):
        assert controls.CP.to_dict() == cp.to_dict()
        assert not controls.ordinary_axis_ack_required
        feed(controls, 1_000_000_000, 0, active=False, enabled=False, can_valid=True, can_timeout=False)
        command, lateral = controls.state_control()
        assert not command.enabled and not command.latActive and not command.longActive
        controls.publish(command, lateral)
        completed.append("controlsd")

      transport.setattr(controlsd.Controls, "run", run_controls)
      controlsd.main()

      messages = {}
      send = card.pm.send
      drain = messaging.drain_sock_raw
      can_sock = card.can_sock
      pending = []

      def observe(service, message):
        assert service != "sendcan"
        if service in ("carParams", "carState", "carOutput"):
          messages[service] = message.to_dict()
        send(service, message)

      def receive(sock, *args, **kwargs):
        if sock is can_sock:
          return [pending.pop()]
        return drain(sock, *args, **kwargs)

      transport.setattr(card.pm, "send", observe)
      transport.setattr(messaging, "drain_sock_raw", receive)
      events = messaging.new_message("onroadEvents", 0, valid=True)
      request = messaging.new_message("carControl", valid=True)
      request.carControl = control()
      card.sm.update_msgs(1., [events.as_reader(), request.as_reader()])
      for batch, fault in ((initial, False), (packets(), False), (packets(cpu={"CPU_2_VIOL": 1}), True)):
        pending.append(can_list_to_can_capnp(batch))
        card.step()
        assert not pending
        assert card.initialized_prev and not card.ci_initialized
        assert messages["carParams"]["carParams"] == cp.to_dict()
        state = messages["carState"]["carState"]
        assert state["canValid"] and state["steerFaultTemporary"] == fault
        output = messages["carOutput"]["carOutput"]["actuatorsOutput"]
        assert output["torque"] == output["accel"] == 0
        assert not card.CI.CC.gen2.candidates and card.CI.CC.frame == 0
      completed.append("card")

    transport.setattr(card_module.Car, "card_thread", run_card)
    try:
      card_module.main()
      assert completed == ["controlsd", "card"] and affinity == [[6]]
    finally:
      transport.undo()
      gc.collect()
