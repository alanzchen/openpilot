"""Three-bus Mazda3 Gen2 state, independently of stock Mazda AOL."""
from dataclasses import dataclass

from opendbc.can import CANParser
from opendbc.car import Bus, create_button_events, structs
from opendbc.car.common.conversions import Conversions as CV
from opendbc.car.mazda.discovery import gen2_conflict
from opendbc.car.mazda.gen2can import mazda2019_checksum
from opendbc.car.mazda.values import GEN2_DRIVER_ALLOWANCE

ButtonType = structs.CarState.ButtonEvent.Type

# Conservative review deadlines in ms, not measurements of a vehicle.
PT = {"STEER": 100, "CRZ_BTNS": 200, "BRAKE_PEDAL": 100, "BRAKE_PEDAL_SLOW": 150, "ACC": 60, "CRUZE_STATE": 250}
CAM = {"ENGINE_DATA": 60, "WHEEL_SPEEDS": 100, "SPEED": 120, "GEAR": 200}
BODY = {"TI_FEEDBACK": 60}


class Gen2Parser(CANParser):
  """Reject truncated frames before the general decoder can zero-fill missing signals."""

  def __init__(self, dbc, bus, deadlines, optional=()):
    super().__init__(dbc, [(name, 0) for name in deadlines] + [(name, float("nan")) for name in optional], bus)
    self.deadlines = deadlines
    self.now_ns = 0
    self.raw = {}
    self.edge_inputs = {}
    self.edge_deadlines = {self.dbc.name_to_msg[name].address: ms * 1_000_000
                           for name, ms in deadlines.items() if name != "CRUZE_STATE"}
    self.ready_at_cruise = False
    self.acc_at_cruise = False
    self.invalid_before_ns = 0
    self.integrity = False

  def update(self, strings, sendcan=False):
    if strings and not isinstance(strings[0], list | tuple):
      strings = [strings]
    self.integrity = bool(strings) and not sendcan
    packets = []
    for stamp, frames in strings:
      if stamp <= self.now_ns:
        self.integrity = False
        continue
      self.now_ns = stamp
      accepted = []
      samples = {}
      for addr, data, bus in frames:
        if bus >= 128:
          continue  # host echoes cannot satisfy RX
        if gen2_conflict(bus, addr):
          self.integrity = False
        # All three parsers see the same ordered batch. Snapshot the inputs
        # at 0x44A, before a later packet can complete an earlier cruise edge.
        if bus == 0 and addr == 0x44A and len(data) == 8:
          self.ready_at_cruise = all(key in self.edge_inputs and 0 <= stamp - self.edge_inputs[key] <= limit
                                     for key, limit in self.edge_deadlines.items())
          if self.bus == 0:
            self.acc_at_cruise = 0x220 in self.raw and bool(self.raw[0x220][2] & 4)
        if bus != self.bus or addr not in self.addresses:
          continue
        if (len(data) != 8 or samples.setdefault(addr, data) != data or
            (addr == 0x220 and mazda2019_checksum(addr, None, data) != data[7])):
          self.integrity = False
          continue
        if addr in self.edge_deadlines:
          self.edge_inputs[addr] = stamp
        if addr == 0x220:
          self.raw[addr] = bytes(data)
        accepted.append((addr, data, bus))
      packets.append((stamp, accepted))
    updated = super().update(packets, sendcan)
    # A good last value must not conceal a transient override earlier in the batch.
    if self.bus == 0:
      checks = (("BRAKE_PEDAL", "BRAKE_PRESSED"), ("BRAKE_PEDAL", "BRAKE_NOT_PRESSED"),
                ("BRAKE_PEDAL_SLOW", "BRAKE_PEDAL_PRESSED"), ("CRZ_BTNS", "CAN"), ("CRZ_BTNS", "RES"),
                ("ACC", "ACC_ENABLED"), ("CRUZE_STATE", "CRZ_STATE"))
      self.integrity &= all(len(set(self.vl_all[name][key])) <= 1 for name, key in checks)
      # An enabled stock request outside the replay envelope invalidates the batch.
      acc = self.vl_all["ACC"]
      self.integrity &= all(not enabled or 1300 <= raw <= 2400 for enabled, raw in
                            zip(acc["ACC_ENABLED"], acc["ACCEL_CMD"], strict=True))
    elif self.bus == 1:
      ti = self.vl_all["TI_FEEDBACK"]
      self.integrity &= not any(abs(v) > GEN2_DRIVER_ALLOWANCE for v in ti["STEER_TORQUE_SENSOR"][:-1])
      self.integrity &= all(len(set(ti[f"CPU_{i}_{field}"])) <= 1 for i in range(4) for field in ("STATE", "VIOL"))
    else:
      self.integrity &= not any(self.vl_all["ENGINE_DATA"]["PEDAL_GAS"][:-1])
      self.integrity &= all(1 <= v <= 6 for v in self.vl_all["GEAR"]["GEAR"][:-1])
    if not self.integrity:
      self.edge_inputs.clear()
      self.invalid_before_ns = self.now_ns
    return updated

  def stamp(self, name):
    return next(iter(self.ts_nanos[name].values()))

  def fresh(self, name, now_ns):
    stamp = self.stamp(name)
    return stamp > self.invalid_before_ns and 0 <= now_ns - stamp <= self.deadlines[name] * 1_000_000

  def healthy(self, now_ns):
    return self.integrity and all(self.fresh(name, now_ns) for name in self.deadlines)

  @property
  def can_valid(self):
    return self.healthy(self.now_ns) and super().can_valid


def gen2_parsers(dbc):
  return {
    Bus.pt: Gen2Parser(dbc, 0, PT, ("BLINK_INFO", "SYSTEM_SETTINGS")),
    Bus.body: Gen2Parser(dbc, 1, BODY, ("TI_FEEDBACK2", "TI_FEEDBACK3")),
    Bus.cam: Gen2Parser(dbc, 2, CAM),
  }


@dataclass(frozen=True)
class TIFeedback:
  timestamp_ns: int
  states: tuple[int, ...]
  violations: tuple[int, ...]
  torque: int

  def healthy(self, now_ns):
    # RUN=3 is a review hypothesis from the donor TI_STATE enum. The Gen2
    # DBC does not define a firmware version or confirm that enumeration.
    return (self.timestamp_ns > 0 and 0 <= now_ns - self.timestamp_ns <= 60_000_000 and
            self.states == (3, 3, 3, 3) and not any(self.violations))


class Gen2State:
  def __init__(self):
    self.feedback = TIFeedback(0, (), (), 0)
    self.now_ns = 0
    self.stock_acc = None
    self.acc_stamp = 0
    self.accel_raw = 0
    self.acc_enabled = False
    self.cruise = 0
    self.cruise_stamp = 0
    self.cruise_qualified = False
    self.buttons = {"CAN": 0, "RES": 0, "SET_P": 0, "SET_M": 0}
    self.resume_edge_ns = 0
    self.stopped_since_ns = 0
    self.parsers = {}

  def healthy(self, now_ns):
    return (self.now_ns > 0 and 0 <= now_ns - self.now_ns <= 30_000_000 and self.feedback.healthy(now_ns)
            and all(p.healthy(now_ns) for p in self.parsers.values()))

  def update(self, cs, parsers):
    self.parsers = parsers
    pt, cam, body = parsers[Bus.pt], parsers[Bus.cam], parsers[Bus.body]
    if pt.now_ns - self.now_ns > 30_000_000:
      self.stopped_since_ns = 0
    self.now_ns = pt.now_ns
    ret = structs.CarState()
    wheel = cam.vl["WHEEL_SPEEDS"]
    cs.parse_wheel_speeds(ret, wheel["FL"], wheel["FR"], wheel["RL"], wheel["RR"])
    ret.gearShifter = cs.parse_gear_shifter(cs.shifter_values.get(int(cam.vl["GEAR"]["GEAR"])))
    ret.steeringAngleDeg = pt.vl["STEER"]["STEER_ANGLE"]
    ret.steeringRateDeg = pt.vl["STEER"]["STEER_RATE"]
    blink = pt.vl["BLINK_INFO"]
    ret.leftBlinker, ret.rightBlinker = cs.update_blinker_from_lamp(100, blink["LEFT_BLINK"] == 1, blink["RIGHT_BLINK"] == 1)
    ret.gasPressed = cam.vl["ENGINE_DATA"]["PEDAL_GAS"] > 0
    # The donor controller and safety model used two different brake sources.
    fast = bool(pt.vl["BRAKE_PEDAL"]["BRAKE_PRESSED"])
    slow = bool(pt.vl["BRAKE_PEDAL_SLOW"]["BRAKE_PEDAL_PRESSED"])
    ret.brakePressed = fast or slow
    redundant = bool(pt.vl["BRAKE_PEDAL"]["BRAKE_NOT_PRESSED"])
    wheels_stopped = all(abs(wheel[key]) <= .10001 for key in ("FL", "FR", "RL", "RR"))
    speed_stopped = cam.vl["SPEED"]["SPEED"] <= .1
    ret.vehicleSensorsInvalid = fast != slow or fast == redundant or wheels_stopped != speed_stopped
    ret.standstill = (cam.fresh("SPEED", self.now_ns) and cam.fresh("WHEEL_SPEEDS", self.now_ns) and
                      speed_stopped and wheels_stopped)

    ti = body.vl["TI_FEEDBACK"]
    self.feedback = TIFeedback(body.stamp("TI_FEEDBACK"), tuple(int(ti[f"CPU_{i}_STATE"]) for i in range(4)),
                               tuple(int(ti[f"CPU_{i}_VIOL"]) for i in range(4)), int(ti["STEER_TORQUE_SENSOR"]))
    ret.steeringTorque = self.feedback.torque
    ret.steeringPressed = abs(ret.steeringTorque) > GEN2_DRIVER_ALLOWANCE
    ret.steerFaultTemporary = not body.healthy(self.now_ns) or not self.feedback.healthy(self.now_ns)
    stopped = ret.standstill and not ret.vehicleSensorsInvalid and self.healthy(self.now_ns)
    self.stopped_since_ns = (self.stopped_since_ns or self.now_ns) if stopped else 0

    cruise = pt.vl["CRUZE_STATE"]
    self.cruise_stamp = pt.stamp("CRUZE_STATE")
    self.cruise = int(cruise["CRZ_STATE"]) if pt.fresh("CRUZE_STATE", self.now_ns) else 0
    ret.cruiseState.available = self.cruise in (1, 2, 4)
    ret.cruiseState.enabled = self.cruise == 2
    ret.cruiseState.standstill = ret.standstill
    if pt.stamp("SYSTEM_SETTINGS") and self.cruise:
      scale = CV.MPH_TO_MS if pt.vl["SYSTEM_SETTINGS"]["IMPERIAL_UNIT"] else CV.KPH_TO_MS
      ret.cruiseState.speed = cruise["CRZ_SPEED"] * scale

    self.acc_stamp = pt.stamp("ACC")
    self.stock_acc = pt.raw.get(0x220)
    self.accel_raw = int(pt.vl["ACC"]["ACCEL_CMD"])
    self.acc_enabled = bool(pt.vl["ACC"]["ACC_ENABLED"]) and pt.fresh("ACC", self.now_ns)
    ret.accFaulted = (self.cruise not in (0, 1, 2, 4) or (self.cruise == 2 and not self.acc_enabled) or
                      (bool(pt.vl["ACC"]["ACC_ENABLED"]) and not 1300 <= self.accel_raw <= 2400))
    events = []
    for key, button in (("CAN", ButtonType.cancel), ("RES", ButtonType.resumeCruise),
                        ("SET_P", ButtonType.accelCruise), ("SET_M", ButtonType.decelCruise)):
      current = int(pt.vl["CRZ_BTNS"][key])
      events.extend(create_button_events(current, self.buttons[key], {1: button}))
      if key == "RES" and current and not self.buttons[key]:
        self.resume_edge_ns = pt.stamp("CRZ_BTNS")
      self.buttons[key] = current
    ret.buttonEvents = events
    self.cruise_qualified = all(p.ready_at_cruise for p in self.parsers.values()) and (self.cruise != 2 or pt.acc_at_cruise)
    # After an override, the recovery sample must itself precede a new READY.
    if ret.brakePressed or ret.vehicleSensorsInvalid or self.buttons["CAN"]:
      pt.edge_inputs.clear()
    if ret.gasPressed or ret.gearShifter != structs.CarState.GearShifter.drive:
      cam.edge_inputs.clear()
    if ret.steeringPressed or ret.steerFaultTemporary:
      body.edge_inputs.clear()
    return ret
