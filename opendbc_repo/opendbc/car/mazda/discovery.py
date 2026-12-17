# Legacy Mazda powertrain and camera traffic selects diagnostic wiring only.
# Identification still requires the normal live firmware/CAN match.
NORMAL_BUS0_LAYOUT = {(0, 0x09D), (0, 0x165), (0, 0x202),
                      (0, 0x21C), (0, 0x240), (2, 0x243)}


# Gen2 is wired differently. These frames identify a diagnostic bus only.
GEN2_LAYOUT = {(0, 0x082), (0, 0x09F), (0, 0x220), (0, 0x43F), (0, 0x44A),
               (2, 0x202), (2, 0x215), (2, 0x217), (2, 0x228)}
GEN2_TI_LAYOUT = GEN2_LAYOUT | {(0, 0x09D), (1, 0x24B)}
GEN2_BUSES = {addr: bus for bus, addr in GEN2_TI_LAYOUT}


def gen2_conflict(bus, addr):
  return bus >= 3 or addr in (0x249, 0x24A) or (bus == 2 and addr == 0x243) or GEN2_BUSES.get(addr, bus) != bus


def retain_gen2_conflicts(fingerprint, packets):
  # The shared fingerprint records the last DLC per address. Preserve conflicting
  # observations from discovery and the drain, without crediting early good data.
  for packet in packets:
    for frame in packet:
      bus, addr = frame.src, frame.address
      if bus < 128 and (gen2_conflict(bus, addr) or (addr in GEN2_BUSES and len(frame.dat) != 8)):
        fingerprint.setdefault(bus, {})[addr] = len(frame.dat)


def gen2_firmware_matches(car_fw):
  from opendbc.car.mazda.fingerprints import FW_VERSIONS
  from opendbc.car.mazda.values import CAR

  expected = FW_VERSIONS[CAR.MAZDA_3_2019]
  observed = {(fw.ecu.raw, fw.address, fw.subAddress or None, bytes(fw.fwVersion), fw.bus)
              for fw in car_fw if fw.brand == 'mazda' and not fw.logging}
  return observed == {(ecu, addr, sub, version, 0) for (ecu, addr, sub), versions in expected.items() for version in versions}


def gen2_ti_evidence(fingerprint, car_fw):
  # No second Panda, legacy TI, conflicting source or command on the destination.
  return (gen2_firmware_matches(car_fw) and all(fingerprint.get(bus, {}).get(addr) == 8 for bus, addr in GEN2_TI_LAYOUT)
          and not any(gen2_conflict(bus, addr) for bus, frames in fingerprint.items() for addr in frames))


def normal_bus0_topology(packets):
  seen, bad = set(), set()
  for packet in packets:
    for frame in packet:
      key = (frame.src, frame.address)
      if key in NORMAL_BUS0_LAYOUT or key in GEN2_LAYOUT:
        (seen if len(frame.dat) == 8 else bad).add(key)
  return any(layout <= seen and not layout & bad for layout in (NORMAL_BUS0_LAYOUT, GEN2_LAYOUT))
