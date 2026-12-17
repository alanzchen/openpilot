#!/usr/bin/env python3
from functools import cache

import numpy as np

from opendbc.car import get_safety_config, structs
from opendbc.car.common.conversions import Conversions as CV
from opendbc.car.interfaces import CarInterfaceBase
from opendbc.car.mazda.carcontroller import CarController
from opendbc.car.mazda.carstate import CarState
from opendbc.car.mazda.discovery import gen2_ti_evidence
from opendbc.car.mazda.values import CAR, LKAS_LIMITS, MazdaFlags


_CX5_EPS_SWAP_FW = {
  ('engine', 0x7E0): b'PX2H-188K2-E'.ljust(24, b'\x00'),
  ('transmission', 0x7E1): b'PYB2-21PS1-G'.ljust(24, b'\x00'),
  ('eps', 0x730): b'KSD5-3210X-C-00'.ljust(24, b'\x00'),
}


def _has_cx5_eps_swap(car_fw):
  observed = {(str(fw.ecu), fw.address, bytes(fw.fwVersion)) for fw in car_fw
              if fw.brand == 'mazda' and fw.bus == 0 and fw.subAddress == 0 and not fw.logging and
              (str(fw.ecu), fw.address) in _CX5_EPS_SWAP_FW}
  return observed == {(ecu, address, version) for (ecu, address), version in _CX5_EPS_SWAP_FW.items()}


@cache
def _gen2_torque_table():
  # MoreTore's sigmoid plus linear curve, sampled at the original resolution.
  accels = np.arange(-8., 8., .01)
  return accels, .3 * np.tanh(2.3 * accels) + .134 * accels


class CarInterface(CarInterfaceBase):
  CarState = CarState
  CarController = CarController

  def torque_from_lateral_accel(self):
    if self.CP.carFingerprint != CAR.MAZDA_3_2019:
      return super().torque_from_lateral_accel()
    accels, torques = _gen2_torque_table()
    return lambda lateral_acceleration, torque_params: float(np.interp(lateral_acceleration, accels, torques))

  def lateral_accel_from_torque(self):
    if self.CP.carFingerprint != CAR.MAZDA_3_2019:
      return super().lateral_accel_from_torque()
    accels, torques = _gen2_torque_table()
    return lambda torque, torque_params: float(np.interp(torque, torques, accels))

  @staticmethod
  def _get_params(ret: structs.CarParams, candidate, fingerprint, car_fw, alpha_long, is_release, docs) -> structs.CarParams:
    ret.brand = "mazda"
    if candidate == CAR.MAZDA_3_2019:
      if not docs and not is_release and gen2_ti_evidence(fingerprint, car_fw):
        ret.flags |= int(MazdaFlags.TORQUE_INTERCEPTOR)
      ret.transmissionType = structs.CarParams.TransmissionType.automatic
      ret.radarUnavailable = True
      ret.steerActuatorDelay = 0.5
      ret.steerLimitTimer = 0.8
      CarInterfaceBase.configure_torque_tune(candidate, ret.lateralTuning)
      ret.stopAccel = -0.5
      ret.longitudinalActuatorDelay = 0.35
      ret.longitudinalTuning.kiBP = [0., 35.]
      ret.longitudinalTuning.kiV = [0.1, 0.1]
      # Unverified interceptor semantics and ACC handover. No runtime grant,
      # even with developer overrides or alpha longitudinal requested.
      ret.dashcamOnly = True
      ret.passive = True
      ret.pcmCruise = False
      ret.autoResumeSng = False
      ret.openpilotLongitudinalControl = False
      ret.alphaLongitudinalAvailable = False
      ret.safetyConfigs = [get_safety_config(structs.CarParams.SafetyModel.noOutput)]
      return ret
    ret.safetyConfigs = [get_safety_config(structs.CarParams.SafetyModel.mazda)]
    ret.radarUnavailable = True
    ret.deprecated.enableBsm = True

    ret.dashcamOnly = candidate not in (CAR.MAZDA_CX5, CAR.MAZDA_CX5_2022, CAR.MAZDA_CX9_2021)

    ret.steerActuatorDelay = 0.1
    ret.steerLimitTimer = 0.8

    CarInterfaceBase.configure_torque_tune(candidate, ret.lateralTuning)

    eps_swap = candidate == CAR.MAZDA_CX5 and _has_cx5_eps_swap(car_fw)
    # Both low-speed profiles still use the EPS LKAS_BLOCK signal in CarState.
    if candidate != CAR.MAZDA_CX5_2022 and not eps_swap:
      ret.minSteerSpeed = LKAS_LIMITS.DISABLE_SPEED * CV.KPH_TO_MS

    ret.centerToFront = ret.wheelbase * 0.41

    return ret
