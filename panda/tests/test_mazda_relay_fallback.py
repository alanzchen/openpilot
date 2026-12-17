"""Compile Panda's real mode selector and safety registry with observable fake hardware."""
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("debug", (False, True))
@pytest.mark.parametrize("h7", (False, True))
def test_mazda_rejects_legacy_words_before_relay(tmp_path, debug, h7):
  source = (ROOT / "panda/board/main.c").read_text()
  begin = source.index("void set_safety_mode(uint16_t mode, uint16_t param) {")
  selector = source[begin:source.index("\n}", begin) + 2]
  harness = r"""
#include <assert.h>
#include <stdint.h>
#include <stdbool.h>
#include <string.h>
#include <stdlib.h>
#include "opendbc/safety/can.h"
uint32_t microsecond_timer_get(void) { return 1000U; }
#include "opendbc/safety/safety.h"

// Other registered modes can schedule sends. None may fire during selection.
void can_set_checksum(CANPacket_t *msg) { (void)msg; abort(); }
void can_send(CANPacket_t *msg, uint8_t bus, bool skip) { (void)msg; (void)bus; (void)skip; abort(); }
#define PERMANENT_FAULTS 1U
#define CAN_MODE_NORMAL 0U
#define CAN_MODE_OBD_CAN2 1U
#define CANIF_FROM_CAN_NUM(n) (n)
static unsigned int faults, safety_tx_blocked, safety_rx_invalid, heartbeat_counter, relay_calls, init_calls, can_mode;
static bool can_silent, heartbeat_lost, intercept, second;
static void hardware_mode(unsigned int mode) { can_mode = mode; }
static struct { void (*set_can_mode)(unsigned int); } board = {hardware_mode}, *current_board = &board;
static void set_intercept_relay(bool first, bool other) { intercept = first; second = other; relay_calls++; }
static void print(const char *s) { (void)s; }
static void assert_fatal(bool ok, const char *s) { (void)s; assert(ok); }
static void can_clear_send(unsigned int bus, int n) { (void)bus; (void)n; }
static void can_init_all(void) { init_calls++; }
#ifdef STM32H7
static void mpu_safety_open(void) {}
static void mpu_safety_close(void) {}
#endif
""" + selector + r"""
int main(void) {
  for (int exp = 0; exp <= 32; exp += 32) {
    alternative_experience = exp;
    for (uint32_t word = 1U; word <= UINT16_MAX; word++) {
      // Begin with normal stock Mazda selected, including the stock AOL case.
      set_safety_mode(SAFETY_MAZDA, 0U);
      assert(current_safety_mode == SAFETY_MAZDA && intercept && !second && !can_silent);
      assert(current_safety_param == 0U && current_safety_config.tx_msgs_len == 3);
      relay_calls = 0U;
      init_calls = 0U;
      controls_allowed = true;
      set_safety_mode(SAFETY_MAZDA, (uint16_t)word);
      assert(current_safety_mode == SAFETY_SILENT && current_safety_param == 0U);
      assert(!controls_allowed && current_safety_config.tx_msgs_len == 0);
      assert(!intercept && !second && can_silent && can_mode == CAN_MODE_NORMAL);
      assert(relay_calls == 1U && init_calls == 1U && safety_fwd_hook(0, 0x220) == -1);
    }
  }
  set_safety_mode(SAFETY_NOOUTPUT, 0U);
  assert(current_safety_mode == SAFETY_NOOUTPUT && !intercept && !second && !can_silent);
  assert(current_safety_config.tx_msgs_len == 0 && current_safety_config.disable_forwarding);
  return 0;
}
"""
  binary = tmp_path / "mazda_registry"
  flags = (["-DALLOW_DEBUG"] if debug else []) + (["-DSTM32H7"] if h7 else [])
  subprocess.run(["cc", "-std=gnu11", "-Wall", "-Wextra", "-Werror", "-O0", "-fsanitize=undefined", "-fno-sanitize-recover=undefined",
                  "-I", str(ROOT / "opendbc_repo"), *flags, "-x", "c", "-", "-o", str(binary)], input=harness, text=True, check=True)
  subprocess.run([str(binary)], check=True, timeout=30)


def test_candidate_bytes_rejected_by_real_panda_usb_decoder(tmp_path):
  from opendbc.car.mazda.tests.gen2_fixture import Replay
  from panda import pack_can_buffer

  # Use the repository's fake STM, real packet decoder and real CAN queues.
  # No USB handle, device, socket or CAN interface is opened.
  payload, = pack_can_buffer(Replay().arm())
  assert len(payload) == 28
  harness = r"""
#include <assert.h>
#include "panda/tests/libpanda/panda.c"

int main(void) {
  uint8_t payload[28];
  assert(fread(payload, 1U, sizeof(payload), stdin) == sizeof(payload));
  const uint16_t modes[][2] = {{SAFETY_NOOUTPUT, 0U}, {SAFETY_MAZDA, 0U}, {SAFETY_MAZDA, 2U}, {SAFETY_MAZDA, 10U}};
  for (unsigned int i = 0; i < sizeof(modes) / sizeof(modes[0]); i++) {
    assert(set_safety_hooks(modes[i][0], modes[i][1]) == (modes[i][1] ? -1 : 0));
    for (unsigned int split = 1; split <= sizeof(payload); split++) {
      comms_can_reset();
      const uint32_t before = safety_tx_blocked;
      comms_can_write(payload, split);
      if (split < sizeof(payload)) {
        comms_can_write(&payload[split], sizeof(payload) - split);
      }
      assert(safety_tx_blocked == before + 2U);
      CANPacket_t msg = {0};
      assert(!can_pop(tx1_q, &msg) && !can_pop(tx2_q, &msg) && !can_pop(tx3_q, &msg));
      assert(can_pop(rx_q, &msg) && msg.rejected && !msg.returned && can_check_checksum(&msg));
      assert(msg.addr == 0x249U && msg.bus == 1U && GET_LEN(&msg) == 8U);
      assert(can_pop(rx_q, &msg) && msg.rejected && !msg.returned && can_check_checksum(&msg));
      assert(msg.addr == 0x220U && msg.bus == 2U && GET_LEN(&msg) == 8U);
      assert(!can_pop(rx_q, &msg));
    }
  }
  return 0;
}
"""
  binary = tmp_path / "mazda_usb"
  subprocess.run(["cc", "-std=gnu11", "-O0", "-fno-builtin", "-Werror", "-Wno-pointer-to-int-cast",
                  "-fsanitize=undefined", "-fno-sanitize-recover=undefined", "-I", str(ROOT), "-I", str(ROOT / "panda"),
                  "-I", str(ROOT / "panda/board"), "-I", str(ROOT / "opendbc_repo"), "-x", "c", "-", "-o", str(binary)],
                 input=harness, text=True, check=True)
  subprocess.run([str(binary)], input=payload, check=True, timeout=30)
