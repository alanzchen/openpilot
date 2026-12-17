"""Read a local cereal log and check Mazda3 candidates against host-only native hooks."""
import argparse
import bz2
import json
import tempfile
from pathlib import Path

import zstandard

from opendbc.car import gen_empty_fingerprint
from opendbc.car.mazda.discovery import GEN2_BUSES
from opendbc.car.mazda.gen2controller import AccMode, Gen2Config
from opendbc.safety import LEN_TO_DLC
from opendbc.safety.tests.libsafety import libsafety_py
from openpilot.cereal import log
from openpilot.starpilot.car.mazda.review import Gen2Review

# Replay deadlines only. Never consult Params or subscribe to a live service.
MAX_AGE_NS = {"selfdriveState": 100_000_000, "longitudinalPlan": 100_000_000,
              "vehicleParameters": 250_000_000, "controlsState": 30_000_000}


def events_from_file(path: Path):
  if not path.is_file():
    raise ValueError("a local cereal log file is required")
  if path.suffix == ".zst":
    with zstandard.open(path, "rb") as stream:
      data = stream.read()
  elif path.suffix == ".bz2":
    data = bz2.decompress(path.read_bytes())
  else:
    data = path.read_bytes()
  yield from log.Event.read_multiple_bytes(data)


def prepare(events, config):
  records = []
  identities = []
  last = {}
  fp = gen_empty_fingerprint()
  first_can = None
  for event in events:
    service = event.which()
    if service not in MAX_AGE_NS and service not in ("carParams", "carControl", "can"):
      continue
    now = event.logMonoTime
    if now <= last.get(service, 0):
      raise ValueError(f"non-monotonic {service} timestamp")
    last[service] = now
    if service == "carParams":
      if not event.valid:
        raise ValueError("invalid carParams")
      identities.append(event.carParams)
      continue
    if service == "can" and event.valid:
      first_can = first_can or now
      if now - first_can <= 1_000_000_000:
        for msg in event.can:
          if msg.src < 128:
            if msg.address in GEN2_BUSES and len(msg.dat) != 8:
              raise ValueError("conflicting Gen2 DLC during identification")
            fp.setdefault(msg.src, {})[msg.address] = len(msg.dat)
    records.append(event)
  if not identities or first_can is None or "carControl" not in last:
    raise ValueError("expected carParams, CAN and carControl in a single segment")
  # Every CP in the segment must identify the same supported configuration.
  review = Gen2Review(identities[0], fp, config)
  for cp in identities[1:]:
    if cp.carVin != identities[0].carVin:
      raise ValueError("mixed vehicle identities")
    Gen2Review(cp, fp, config)
  # Loggers may interleave producers. Never move a future sample before a command.
  records.sort(key=lambda event: (event.logMonoTime, event.which() == "carControl"))
  return review, records


def replay(events, config, native):
  review, records = prepare(events, config)
  native.init_tests()
  if not native.safety_test_mazda_gen2_start():
    raise RuntimeError("native review policy unavailable")
  counts = {"cycles": 0, "inhibited": 0, "steering": 0, "acc": 0, "rejected": 0}
  latest, batch = {}, []

  def current(key, now):
    sample = latest.get(key)
    if sample is not None and sample.valid and 0 <= now - sample.logMonoTime <= MAX_AGE_NS[key]:
      return getattr(sample, key)
    return None

  batch_valid = True
  for event in records:
    key, now = event.which(), event.logMonoTime
    if key in MAX_AGE_NS:
      latest[key] = event
      continue
    native.set_timer((now // 1000) & 0xFFFFFFFF)
    if key == "can":
      frames = []
      batch_valid &= event.valid
      for msg in event.can:
        if msg.src >= 128:
          continue
        if msg.src > 7 or len(msg.dat) not in LEN_TO_DLC:
          batch_valid = False
          continue
        frames.append((msg.address, msg.dat, msg.src))
        if event.valid:
          native.safety_rx_hook(libsafety_py.make_CANPacket(msg.address, msg.src, msg.dat))
      batch.append((now, frames))
      continue
    cs = current("controlsState", now)
    frames = review.step(now, batch if batch_valid else [], event.carControl if event.valid else None,
                         selfdrive=current("selfdriveState", now), plan=current("longitudinalPlan", now),
                         params=current("vehicleParameters", now), curvature=cs.desiredCurvature if cs is not None else None)
    batch, batch_valid = [], True
    cc = review.last_command
    native.safety_test_mazda_gen2_request(cc.enabled and not cc.cruiseControl.cancel and not cc.cruiseControl.override,
                                         cc.latActive, cc.longActive, cc.cruiseControl.resume)
    counts["cycles"] += 1
    counts["inhibited"] += int(not frames)
    for addr, data, bus in frames:
      if native.safety_tx_hook(libsafety_py.make_CANPacket(addr, bus, data)):
        counts[{0x249: "steering", 0x220: "acc"}[addr]] += 1
      else:
        counts["rejected"] += 1
  return counts


def main(argv=None):
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("log", type=Path, help="one local rlog segment (raw, .bz2 or .zst)")
  parser.add_argument("--lateral", action="store_true")
  parser.add_argument("--longitudinal", choices=[m.value for m in AccMode], default=AccMode.OFF.value)
  args = parser.parse_args(argv)
  config = Gen2Config(args.lateral, AccMode(args.longitudinal))
  with tempfile.TemporaryDirectory() as directory:
    native = libsafety_py.ffi.dlopen(libsafety_py._build_libsafety(release=True, output_dir=directory))
    try:
      counts = replay(events_from_file(args.log), config, native)
    finally:
      libsafety_py.ffi.dlclose(native)
  print(json.dumps(counts, sort_keys=True))
  # Requested axes without any coverage must not appear to have passed.
  return int(bool(counts["rejected"] or (config.lateral and not counts["steering"]) or
                  (config.longitudinal != AccMode.OFF and not counts["acc"])))


if __name__ == "__main__":
  raise SystemExit(main())
