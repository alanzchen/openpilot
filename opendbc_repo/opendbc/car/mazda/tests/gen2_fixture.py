"""Synthetic transport for the recorded automatic-transmission Mazda3 firmware."""
from opendbc.can import CANPacker
from opendbc.car import gen_empty_fingerprint, structs
from opendbc.car.can_definitions import CanData
from opendbc.car.mazda.gen2controller import AccMode, Gen2Config
from opendbc.car.mazda.interface import CarInterface
from opendbc.car.mazda.values import CAR

Ecu = structs.CarParams.Ecu
RECORDED_FW = (
  (Ecu.engine, 0x7E0, b"PX13-188K2-H"),
  (Ecu.transmission, 0x7E1, b"PX01-21PS1-E"),
  (Ecu.fwdCamera, 0x706, b"BDGF-67WK2-C"),
  (Ecu.eps, 0x730, b"BDGF-3216X-B"),
  (Ecu.fwdRadar, 0x764, b"BDTS-67XK2-A"),
  (Ecu.abs, 0x760, b"BCKA-4300F-E"),
)


def firmware():
  return [structs.CarParams.CarFw(ecu=ecu, address=addr, brand="mazda", fwVersion=part.ljust(24, b"\x00"))
          for ecu, addr, part in RECORDED_FW]


def packets(*, cruise=2, enabled=1, speed=36, driver=0, cpu=None, fast=0, slow=0, gas=0,
            gear=1, cancel=0, resume=0, accel=2000, imperial=0, omit=(), extra=()):
  p = CANPacker("mazda_2019")
  feedback: dict[str, float] = {f"CPU_{i}_STATE": 3 for i in range(4)}
  feedback.update(cpu or {})
  feedback["STEER_TORQUE_SENSOR"] = driver
  values: tuple[tuple[str, int, dict[str, float]], ...] = (
    ("STEER", 0, {"STEER_ANGLE": 12.0, "STEER_RATE": -3.0}),
    ("BLINK_INFO", 0, {"LEFT_BLINK": 1}),
    ("CRZ_BTNS", 0, {"CAN": cancel, "RES": resume}),
    ("SYSTEM_SETTINGS", 0, {"IMPERIAL_UNIT": imperial}),
    ("BRAKE_PEDAL", 0, {"BRAKE_PRESSED": fast, "BRAKE_NOT_PRESSED": 1 - fast}),
    ("BRAKE_PEDAL_SLOW", 0, {"BRAKE_PEDAL_PRESSED": slow}),
    ("WHEEL_SPEEDS", 2, {w: speed for w in ("FL", "FR", "RL", "RR")}),
    ("ENGINE_DATA", 2, {"PEDAL_GAS": gas}),
    ("SPEED", 2, {"SPEED": speed}),
    ("GEAR", 2, {"GEAR": gear}),
    ("TI_FEEDBACK", 1, feedback),
    ("ACC", 0, {"ACCEL_CMD": accel, "ACC_ENABLED": enabled, "NEW_SIGNAL_4": 7, "NEW_SIGNAL_7": 1}),
    ("CRUZE_STATE", 0, {"CRZ_STATE": cruise, "CRZ_SPEED": 60}),
  )
  result = []
  for name, bus, fields in values:
    assert fields.keys() <= p.dbc.name_to_msg[name].sigs.keys()
    if name not in omit:
      result.append(CanData(*p.make_can_msg(name, bus, fields)))
  return result + [CanData(*frame) for frame in extra]


def fingerprint():
  fp = gen_empty_fingerprint()
  for addr, data, bus in packets():
    fp[bus][addr] = len(data)
  return fp


def interface(*, fp=None, fw=None, alpha=False, release=False, docs=False, source="fw", fuzzy=False):
  fw = firmware() if fw is None else fw
  cp = CarInterface.get_params(CAR.MAZDA_3_2019, fingerprint() if fp is None else fp, fw, alpha, release, docs)
  cp.carFw = fw
  cp.fingerprintSource = source
  cp.fuzzyFingerprint = fuzzy
  return CarInterface(cp)


def control(*, enabled=True, lat=True, long=True, torque=.5, accel=-1., cancel=False, override=False, resume=False, phase="pid"):
  cc = structs.CarControl(enabled=enabled, latActive=lat, longActive=long)
  cc.actuators.torque = torque
  cc.actuators.accel = accel
  cc.actuators.longControlState = phase
  cc.cruiseControl.cancel = cancel
  cc.cruiseControl.override = override
  cc.cruiseControl.resume = resume
  return cc


def decoded_acc(data):
  return ((data[2] & 1) << 11) | (data[3] << 3) | (data[4] >> 5)


class Replay:
  def __init__(self, ci=None, mode=AccMode.STARPILOT, lateral=True, safety=None):
    self.ci = ci or interface()
    self.port = self.ci.CC.gen2
    self.port.configure(Gen2Config(lateral, mode))
    self.now = 1_000_000_000
    self.safety = safety
    if safety is not None:
      safety.init_tests()
      assert safety.safety_test_mazda_gen2_start()

  def step(self, cc=None, *, delta=10_000_000, frames=None, **signals):
    self.now += delta
    frames = packets(**signals) if frames is None else frames
    cc = cc or control()
    self.state = self.ci.update([(self.now, frames)])
    if self.safety is not None:
      from opendbc.safety.tests.libsafety.libsafety_py import make_CANPacket
      self.safety.set_timer((self.now // 1000) & 0xFFFFFFFF)
      for addr, data, bus in frames:
        if bus < 128:
          self.safety.safety_rx_hook(make_CANPacket(addr, bus, data))
      self.safety.safety_test_mazda_gen2_request(cc.enabled and not cc.cruiseControl.cancel and not cc.cruiseControl.override,
                                                cc.latActive, cc.longActive, cc.cruiseControl.resume)
    applied, sendcan = self.ci.apply(cc.as_reader(), self.now)
    assert not sendcan and applied.torque == applied.torqueOutputCan == applied.accel == 0.
    return self.port.candidates

  def arm(self, **signals):
    assert not self.step(control(enabled=False), cruise=1, **signals)
    return self.step(**signals)
