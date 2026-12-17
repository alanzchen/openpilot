import pytest

from opendbc.car.fw_versions import match_fw_to_car
from opendbc.car.mazda.values import CAR
from opendbc.car.structs import CarParams
from opendbc.car.vin import VIN_UNKNOWN


# Firmware observed on a 2019 Mazda 3, also recorded by the Mazda FrogPilot fork.
MAZDA3_FW = (
  (CarParams.Ecu.engine, 0x7e0, b"PX13-188K2-H"),
  (CarParams.Ecu.transmission, 0x7e1, b"PX01-21PS1-E"),
  (CarParams.Ecu.fwdCamera, 0x706, b"BDGF-67WK2-C"),
  (CarParams.Ecu.eps, 0x730, b"BDGF-3216X-B"),
  (CarParams.Ecu.fwdRadar, 0x764, b"BDTS-67XK2-A"),
  (CarParams.Ecu.abs, 0x760, b"BCKA-4300F-E"),
)


@pytest.mark.parametrize("unknown_engine", [False, True])
def test_mazda3_recorded_firmware(unknown_engine):
  firmware = [
    CarParams.CarFw(ecu=ecu, address=address, brand="mazda", fwVersion=version.ljust(24, b"\x00"))
    for ecu, address, version in MAZDA3_FW
  ]
  if unknown_engine:
    firmware[0].fwVersion = b"UNKNOWN".ljust(24, b"\x00")

  exact, matches = match_fw_to_car(firmware, VIN_UNKNOWN, allow_fuzzy=False, log=False)
  assert exact
  assert matches == (set() if unknown_engine else {CAR.MAZDA_3_2019})


@pytest.mark.parametrize("alpha_long", [False, True])
def test_gen2_identification_never_enables_controls(alpha_long):
  from opendbc.car import structs
  from opendbc.car.mazda.interface import CarInterface

  cp = CarInterface.get_params(CAR.MAZDA_3_2019, {}, [], alpha_long, False, False)
  assert cp.dashcamOnly and cp.passive
  assert not cp.openpilotLongitudinalControl and not cp.alphaLongitudinalAvailable
  assert [cfg.safetyModel for cfg in cp.safetyConfigs] == [structs.CarParams.SafetyModel.noOutput]
  interface = CarInterface(cp)
  control = structs.CarControl(latActive=True, longActive=True)
  control.cruiseControl.cancel = True
  control.cruiseControl.resume = True
  control.actuators.torque = 0.5
  control.actuators.accel = 1.0
  state = interface.update([])
  assert not state.cruiseState.enabled
  actuators, sends = interface.apply(control, now_nanos=1)
  assert not sends
  assert actuators.torque == actuators.accel == 0.0


def test_gen2_decodes_only_passive_telemetry():
  from opendbc.can import CANPacker
  from opendbc.car.mazda.interface import CarInterface

  interface = CarInterface(CarInterface.get_non_essential_params(CAR.MAZDA_3_2019))
  packer = CANPacker("mazda_2019_passive")
  frames = [
    packer.make_can_msg("STEER", 0, {"STEER_ANGLE": 12.0}),
    packer.make_can_msg("BRAKE_PEDAL", 0, {"BRAKE_PRESSED": 1}),
    packer.make_can_msg("WHEEL_SPEEDS", 2, {wheel: 36.0 for wheel in ("FL", "FR", "RL", "RR")}),
    packer.make_can_msg("ENGINE_DATA", 2, {"PEDAL_GAS": 20}),
    packer.make_can_msg("GEAR", 2, {"GEAR": 0}),
  ]
  state = interface.update([(10_000_000, frames)])
  assert state.steeringAngleDeg == pytest.approx(12.0)
  assert state.vEgoRaw == pytest.approx(10.0)
  assert state.brakePressed and state.gasPressed and not state.cruiseState.available
