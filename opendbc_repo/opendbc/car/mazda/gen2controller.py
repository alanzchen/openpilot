"""Gen2 TI command generation for replay. The caller never transmits these frames."""
import math
from dataclasses import dataclass
from enum import Enum

from opendbc.car import DT_CTRL, structs
from opendbc.car.interfaces import ACCEL_MAX, ACCEL_MIN
from opendbc.car.lateral import apply_driver_steer_torque_limits
from opendbc.car.mazda.discovery import gen2_firmware_matches
from opendbc.car.mazda.gen2can import acc_command, steering_command
from opendbc.car.mazda.values import CAR, CarControllerParams, MazdaFlags

LongState = structs.CarControl.Actuators.LongControlState


class AccMode(Enum):
  OFF = "off"
  STARPILOT = "starpilot"
  BLENDED = "blended"


@dataclass(frozen=True)
class Gen2Config:
  """Review inputs only. No Params, user setting or safety param grants output."""
  lateral: bool = False
  longitudinal: AccMode = AccMode.OFF


def eligible(cp):
  return (cp.brand == "mazda" and cp.carFingerprint == CAR.MAZDA_3_2019 and
          cp.flags == int(MazdaFlags.GEN2 | MazdaFlags.TORQUE_INTERCEPTOR) and
          cp.fingerprintSource == structs.CarParams.FingerprintSource.fw and not cp.fuzzyFingerprint and
          gen2_firmware_matches(cp.carFw) and not cp.pcmCruise and not cp.autoResumeSng and
          cp.transmissionType == structs.CarParams.TransmissionType.automatic and not cp.notCar and
          cp.dashcamOnly and cp.passive and not cp.openpilotLongitudinalControl and not cp.alphaLongitudinalAvailable and
          cp.alternativeExperience == 0 and len(cp.safetyConfigs) == 1 and
          cp.safetyConfigs[0].safetyModel == structs.CarParams.SafetyModel.noOutput and cp.safetyConfigs[0].safetyParam == 0)


class Gen2Controller:
  def __init__(self, cp, packer):
    self.cp = cp
    self.limits = CarControllerParams(cp)
    self.packer = packer
    self.config = Gen2Config()
    self.experimental = None
    self.last_update_ns = 0
    self.last_cruise_ns = 0
    self.candidates = ()
    self.reset()

  def reset(self):
    self.ready = False
    self.engaged = False
    self.torque = 0
    self.counter = 0
    self.last_steer_ns = 0
    self.last_acc_ns = 0
    self.last_stock_ns = 0
    self.resume_until_ns = 0
    self.resume_seen_ns = 0
    self.filtered_acc = None
    self.candidates = ()

  def configure(self, config):
    if type(config.lateral) is not bool or not isinstance(config.longitudinal, AccMode):
      raise ValueError("invalid Mazda review configuration")
    self.config = config
    self.experimental = None
    self.reset()

  def update(self, cc, cs, now_ns):
    self.candidates = ()
    state, rx = cs.out, cs.gen2
    elapsed = now_ns - self.last_update_ns
    self.last_update_ns = now_ns
    new_cruise = rx.cruise_stamp > self.last_cruise_ns
    self.last_cruise_ns = max(self.last_cruise_ns, rx.cruise_stamp)
    if (not (self.config.lateral or self.config.longitudinal != AccMode.OFF) or
        not eligible(self.cp) or not rx.healthy(now_ns) or not state.canValid or state.canTimeout or
        (new_cruise and not rx.cruise_qualified) or
        state.gearShifter != structs.CarState.GearShifter.drive or state.vehicleSensorsInvalid or
        state.steerFaultPermanent or state.steerFaultTemporary or state.steeringPressed or state.accFaulted or
        state.brakePressed or state.gasPressed or state.doorOpen or state.seatbeltUnlatched or
        rx.buttons["CAN"] or cc.cruiseControl.cancel or cc.cruiseControl.override or
        not math.isfinite(cc.actuators.torque) or not math.isfinite(cc.actuators.accel) or
        elapsed <= 0 or ((self.ready or self.engaged) and elapsed > 30_000_000)):
      self.reset()
      return

    # Never arm from a cached enabled state or silently resume after a fault.
    if rx.cruise == 1:
      if new_cruise:
        self.reset()
        self.ready = True
        self.last_stock_ns = rx.acc_stamp
      return
    if rx.cruise != 2 or not cc.enabled or not rx.acc_enabled:
      self.reset()
      return
    if self.ready and new_cruise:
      self.engaged = True
      self.ready = False
      self.resume_seen_ns = rx.resume_edge_ns
    if not self.engaged:
      return

    if not cc.cruiseControl.resume or cc.actuators.longControlState == LongState.stopping:
      self.resume_until_ns = 0
      self.resume_seen_ns = rx.resume_edge_ns
    frames = []
    if self.config.lateral and cc.latActive:
      if not self.last_steer_ns or now_ns - self.last_steer_ns >= 10_000_000:
        requested = round(max(-1., min(1., cc.actuators.torque)) * self.limits.STEER_MAX)
        self.torque = apply_driver_steer_torque_limits(requested, self.torque, state.steeringTorque, self.limits)
        frames.append(steering_command(self.packer, self.torque, self.counter))
        self.counter = (self.counter + 1) & 0xFF
        self.last_steer_ns = now_ns
    elif self.last_steer_ns:
      # No implicit resumption with a stale rack command or counter.
      self.reset()
      return

    if (self.config.longitudinal != AccMode.OFF and cc.longActive and cc.actuators.longControlState != LongState.off and
        (self.config.longitudinal != AccMode.BLENDED or type(self.experimental) is bool)):
      candidate = self._longitudinal(cc, state, rx, now_ns)
      if candidate is not None:
        frames.append(candidate)
    elif self.last_acc_ns:
      # The transition back to stock ACC is unverified. Require a new
      # READY edge for both axes after the longitudinal request goes away.
      self.reset()
      return
    else:
      self.filtered_acc = None
      self.resume_until_ns = 0
      self.resume_seen_ns = rx.resume_edge_ns
      self.last_stock_ns = rx.acc_stamp
    self.candidates = tuple(frames)

  def resume_requested(self, cc, state, rx, now_ns):
    # A request already held at the start of a stop cannot qualify as a new edge.
    return (self.engaged and state.standstill and cc.cruiseControl.resume and
            rx.resume_edge_ns > self.resume_seen_ns and rx.resume_edge_ns - rx.stopped_since_ns >= 500_000_000 and
            0 <= now_ns - rx.resume_edge_ns <= 100_000_000)

  def _longitudinal(self, cc, state, rx, now_ns):
    target = max(ACCEL_MIN, min(ACCEL_MAX, cc.actuators.accel)) * 200 + 2000
    if self.config.longitudinal == AccMode.BLENDED:
      if not self.experimental:
        target = rx.accel_raw
      if not 1300 <= target <= 2400:
        self.filtered_acc = None
        return None
      if self.filtered_acc is None:
        self.filtered_acc = target
      self.filtered_acc += DT_CTRL / (.1 + DT_CTRL) * (target - self.filtered_acc)
      target = self.filtered_acc

    if (rx.stock_acc is None or rx.acc_stamp <= self.last_stock_ns or now_ns - rx.acc_stamp > 20_000_000 or
        (self.last_acc_ns and now_ns - self.last_acc_ns < 20_000_000)):
      return None

    hold = resume = False
    if state.standstill:
      stopped_ns = now_ns - rx.stopped_since_ns
      if cc.actuators.longControlState != LongState.stopping and self.resume_requested(cc, state, rx, now_ns):
        self.resume_seen_ns = rx.resume_edge_ns
        self.resume_until_ns = rx.resume_edge_ns + 500_000_000
      resume = now_ns < self.resume_until_ns
      hold = 500_000_000 <= stopped_ns < 6_000_000_000 and not resume
      if not resume:
        target = min(target, 2000.)
    else:
      self.resume_until_ns = 0
      self.resume_seen_ns = rx.resume_edge_ns

    self.last_acc_ns = now_ns
    self.last_stock_ns = rx.acc_stamp
    return acc_command(self.packer, rx.stock_acc, math.floor(target + .5), hold, resume)
