"""Offline Mazda3 control integration. No Params, transport or Panda connection."""
import math

from opendbc.car import DT_CTRL, structs
from opendbc.car.mazda.gen2controller import AccMode, Gen2Config, eligible
from opendbc.car.mazda.interface import CarInterface
from opendbc.car.mazda.values import CAR
from opendbc.car.vehicle_model import VehicleModel
from openpilot.selfdrive.controls.lib.latcontrol_torque import LatControlTorque
from openpilot.selfdrive.controls.lib.longcontrol import LongControl


def review_interface(recorded, fingerprint):
  # Only reuse identity evidence. Never import a prior build's safety selection,
  # actuator constants, alternative experience or controller state from a log.
  if (recorded.brand != "mazda" or recorded.carFingerprint != CAR.MAZDA_3_2019 or recorded.notCar or
      recorded.fingerprintSource != structs.CarParams.FingerprintSource.fw or recorded.fuzzyFingerprint or
      recorded.transmissionType != structs.CarParams.TransmissionType.automatic):
    raise ValueError("expected a firmware-identified automatic 2019 Mazda3")
  fw = list(recorded.carFw)
  cp = CarInterface.get_params(CAR.MAZDA_3_2019, fingerprint, fw, False, False, False)
  cp.carFw = fw
  cp.fingerprintSource = recorded.fingerprintSource
  if not eligible(cp):
    raise ValueError("incomplete firmware or conflicting Gen2 TI layout")
  return CarInterface(cp)


class Gen2Review:
  """Run stable's actual torque and longitudinal loops on timestamped replay inputs."""

  def __init__(self, recorded, fingerprint, config: Gen2Config):
    self.ci = review_interface(recorded, fingerprint)
    self.cp = self.ci.CP.as_reader()
    self.port = self.ci.CC.gen2
    self.port.configure(config)
    self.model = VehicleModel(self.cp)
    self.lateral = LatControlTorque(self.cp, self.ci, DT_CTRL)
    self.longitudinal = LongControl(self.cp)
    self.last_command = None
    self.steer_limited = False

  def step(self, now_ns, packets, request, *, selfdrive, plan, params, curvature):
    """Accept read-only cereal data. Return candidate bytes only to the review caller."""
    state = self.ci.update(packets)
    cc = request.as_builder() if request is not None else structs.CarControl()
    config = self.port.config
    cc.latActive = cc.latActive and config.lateral
    cc.longActive = cc.longActive and config.longitudinal != AccMode.OFF
    # Ignore recorded actuator outputs. Compute new commands from stable's planners' targets.
    cc.actuators = structs.CarControl.Actuators()
    lat_ok = (params is not None and params.valid and params.sensorValid and params.steerRatioValid and
              params.stiffnessFactorValid and params.angleOffsetValid and params.steerRatio > 0 and
              params.stiffnessFactor > 0 and curvature is not None and
              all(math.isfinite(x) for x in (curvature, params.roll, params.angleOffsetDeg, params.steerRatio, params.stiffnessFactor)))
    long_ok = plan is not None and math.isfinite(plan.aTarget)
    valid = (request is not None and selfdrive is not None and (not cc.latActive or lat_ok) and
             (not cc.longActive or long_ok) and state.canValid and not state.canTimeout)
    cc.enabled = bool(valid and cc.enabled and selfdrive.enabled and selfdrive.active)
    active = (cc.enabled and state.cruiseState.enabled and (self.port.ready or self.port.engaged) and
              not cc.cruiseControl.cancel and not cc.cruiseControl.override and not state.steerFaultTemporary and
              not state.vehicleSensorsInvalid and not state.brakePressed and not state.gasPressed and not state.steeringPressed)
    cc.latActive = cc.latActive and active
    cc.longActive = cc.longActive and active
    if cc.latActive:
      self.model.update_params(params.stiffnessFactor, params.steerRatio)
      torque, _, _ = self.lateral.update(True, state, self.model, params, self.steer_limited, curvature, False, self.cp.steerActuatorDelay)
      cc.actuators.torque = float(torque)
    elif self.last_command is not None and self.last_command.latActive:
      # Discard the delayed curvature and jerk history as well as the PID.
      self.lateral = LatControlTorque(self.cp, self.ci, DT_CTRL)

    # Replace the obsolete CEStatus shared-memory dependency with the recorded
    # selfdriveState signal. Reset the PID on the original positive edge.
    experimental = bool(selfdrive.experimentalMode) if selfdrive is not None else None
    if config.longitudinal == AccMode.BLENDED and experimental and not self.port.experimental:
      self.longitudinal.reset()
    self.port.experimental = experimental
    limits = self.ci.get_pid_accel_limits(self.cp, state.vEgo, state.cruiseState.speed)
    # The old port always hid cruise standstill in longitudinal mode. Here
    # only a coordinated RES edge can release the modeled stop. Preserve the
    # observed CarState for the controller, native checks and inspection.
    long_state = state
    should_stop = bool(long_ok and plan.shouldStop)
    if cc.longActive and state.standstill:
      resuming = (self.port.resume_requested(cc, state, self.ci.CS.gen2, now_ns) or
                  (cc.cruiseControl.resume and now_ns < self.port.resume_until_ns))
      if resuming and not should_stop:
        long_state = state.as_reader().as_builder()
        long_state.cruiseState.standstill = False
      else:
        should_stop = True
    accel = self.longitudinal.update(cc.longActive, long_state, plan.aTarget if long_ok else 0., should_stop, limits)
    cc.actuators.accel = float(accel)
    cc.actuators.longControlState = self.longitudinal.long_control_state
    self.last_command = cc.as_reader()
    applied, outgoing = self.ci.apply(self.last_command, now_ns)
    if outgoing or applied.torque or applied.torqueOutputCan or applied.accel:
      raise RuntimeError("review crossed the no-output boundary")
    if not valid:
      self.port.reset()
    if not self.port.engaged and active:
      # A fault inside apply must also clear the upstream PID and delay buffer.
      self.longitudinal.update(False, state, 0., False, limits)
      self.lateral = LatControlTorque(self.cp, self.ci, DT_CTRL)
    self.steer_limited = bool(cc.latActive and self.port.engaged and
                              abs(cc.actuators.torque * self.port.limits.STEER_MAX - self.port.torque) > 1)
    return self.port.candidates
