"""2019 Mazda3 / TI wire format. No transport or device configuration here."""


def mazda2019_checksum(address, sig, data):
  return (sum(data[:7]) + {0x220: 0x2A, 0x249: 0x53}[address]) & 0xFF


def steering_command(packer, torque, counter):
  # The donor DBC stores the raw uint16, while TI interprets signed two's complement.
  return packer.make_can_msg("EPS_LKAS", 1, {"LKAS_REQUEST": torque & 0xFFFF, "STEER_FEEL": 10000, "COUNTER": counter})


def acc_command(packer, stock, raw_accel, hold, resume):
  # Preserve *all* stock bits outside the four edited fields, even bits absent
  # from the DBC. Repacking the decoded dictionary alone loses those bits.
  data = bytearray(stock)
  edited = packer.pack(0x220, {"ACCEL_CMD": raw_accel, "HOLD": hold, "RESUME": resume})
  for index, mask in ((2, 0x01), (3, 0xFF), (4, 0xE0), (6, 0x42)):
    data[index] = (data[index] & ~mask) | (edited[index] & mask)
  data[7] = mazda2019_checksum(0x220, None, data)
  return 0x220, bytes(data), 2
