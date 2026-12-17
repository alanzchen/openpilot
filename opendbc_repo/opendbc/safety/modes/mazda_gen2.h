#pragma once

// 2019 Mazda3 + TI review policy. Deliberately absent from the Panda registry.
// Only the host libsafety harness supplies the independent axis requests below.
#include "opendbc/safety/declarations.h"

typedef struct {
  bool ready;
  bool engaged;
  bool driver_override;
  bool brake_fast;
  bool brake_slow;
  bool drive;
  bool cancel;
  bool wheel_motion;
  bool speed_motion;
  bool stopped;
  bool res_pressed;
  bool res_edge;
  bool stock_enabled;
  bool stock_available;
  bool lateral;
  bool longitudinal;
  bool resume;
  bool request_seen;
  bool steer_sent;
  bool acc_sent;
  uint8_t counter;
  uint8_t stock[7];
  uint32_t request_ts;
  uint32_t stop_ts;
  uint32_t res_ts;
  uint32_t steer_ts;
  uint32_t acc_ts;
  uint32_t stock_ts;
} MazdaGen2State;

static MazdaGen2State mz2;

static void mazda_gen2_disarm(void) {
  controls_allowed = false;
  mz2.ready = false;
  mz2.engaged = false;
  mz2.res_edge = false;
  mz2.request_seen = false;
  mz2.steer_sent = false;
  mz2.acc_sent = false;
  mz2.stock_available = false;
  mz2.counter = 0U;
  desired_torque_last = 0;
  rt_torque_last = 0;
  ts_torque_check_last = microsecond_timer_get();
}

static uint32_t mazda_gen2_get_checksum(const CANPacket_t *msg) {
  return msg->data[7];
}

static uint32_t mazda_gen2_checksum(const CANPacket_t *msg) {
  uint32_t sum = (msg->addr == 0x220U) ? 0x2AU : 0x53U;
  for (int i = 0; i < 7; i++) {
    sum += msg->data[i];
  }
  return sum & 0xFFU;
}

static int mazda_gen2_accel(const CANPacket_t *msg) {
  return (((uint32_t)msg->data[2] & 1U) << 11) | ((uint32_t)msg->data[3] << 3) | (msg->data[4] >> 5);
}

static bool mazda_gen2_quality(const CANPacket_t *msg) {
  // All four CPU status nibbles must match the provisional RUN value.
  // No Gen1 version, ramp or error bits are assumed to exist on 0x24B.
  bool valid = (msg->fd == 0U) && (msg->extended == 0U) && (msg->returned == 0U) && (msg->rejected == 0U);
  if (msg->addr == 0x24BU) {
    valid = valid && (GET_BYTES_LE(msg, 2, 4) == 0U) && (msg->data[6] == 0x33U) && (msg->data[7] == 0x33U);
  }
  if (msg->addr == 0x09FU) {
    valid = valid && (((msg->data[7] & 0xCU) == 4U) || ((msg->data[7] & 0xCU) == 8U));
  }
  if (msg->addr == 0x220U) {
    const int accel = mazda_gen2_accel(msg);
    valid = valid && (mazda_gen2_checksum(msg) == mazda_gen2_get_checksum(msg)) &&
            (((msg->data[2] & 4U) == 0U) || ((accel >= 1300) && (accel <= 2400)));
  }
  if (!valid) {
    mz2.stopped = false;
    mazda_gen2_disarm();
  }
  return valid;
}

static const RxCheck mazda_gen2_rx_checks[] = {
  {.msg = {{0x082, 0, 8, 50U, .ignore_checksum = true, .ignore_counter = true}, {0}, {0}}},
  {.msg = {{0x09D, 0, 8, 10U, .ignore_checksum = true, .ignore_counter = true}, {0}, {0}}},
  {.msg = {{0x09F, 0, 8, 50U, .ignore_checksum = true, .ignore_counter = true}, {0}, {0}}},
  {.msg = {{0x43F, 0, 8, 20U, .ignore_checksum = true, .ignore_counter = true}, {0}, {0}}},
  {.msg = {{0x220, 0, 8, 50U, .ignore_counter = true}, {0}, {0}}},
  {.msg = {{0x44A, 0, 8, 10U, .ignore_checksum = true, .ignore_counter = true}, {0}, {0}}},
  {.msg = {{0x202, 2, 8, 100U, .ignore_checksum = true, .ignore_counter = true}, {0}, {0}}},
  {.msg = {{0x215, 2, 8, 30U, .ignore_checksum = true, .ignore_counter = true}, {0}, {0}}},
  {.msg = {{0x217, 2, 8, 30U, .ignore_checksum = true, .ignore_counter = true}, {0}, {0}}},
  {.msg = {{0x228, 2, 8, 20U, .ignore_checksum = true, .ignore_counter = true}, {0}, {0}}},
  {.msg = {{0x24B, 1, 8, 50U, .ignore_checksum = true, .ignore_counter = true}, {0}, {0}}},
};

static bool mazda_gen2_fresh(void) {
  // Match the per-source replay deadlines, without waiting for a 1 Hz safety tick.
  static const uint32_t max_age_us[] = {100000U, 200000U, 100000U, 150000U, 60000U, 250000U,
                                        60000U, 100000U, 120000U, 200000U, 60000U};
  _Static_assert(RX_CHECKS_LEN(mazda_gen2_rx_checks) == (sizeof(max_age_us) / sizeof(max_age_us[0])), "missing Gen2 deadline");
  const uint32_t now = microsecond_timer_get();
  bool valid = !safety_rx_checks_invalid && !relay_malfunction && (alternative_experience == 0);
  for (unsigned int i = 0U; i < RX_CHECKS_LEN(mazda_gen2_rx_checks); i++) {
    const RxStatus *s = &rx_status[i];
    valid = valid && s->msg_seen && !s->lagging && s->valid_checksum && s->valid_quality_flag &&
            (s->wrong_counters == 0) && (safety_get_ts_elapsed(now, s->last_timestamp) <= max_age_us[i]);
  }
  return valid;
}

static bool mazda_gen2_clear(void) {
  return mz2.drive && !brake_pressed && !gas_pressed && !mz2.cancel && !mz2.driver_override && mazda_gen2_fresh();
}

static void mazda_gen2_request(bool enabled, bool lateral, bool longitudinal, bool resume) {
  const uint32_t now = microsecond_timer_get();
  if ((mz2.engaged && (!enabled || (safety_get_ts_elapsed(now, mz2.request_ts) > 30000U))) ||
      (mz2.steer_sent && !lateral) || (mz2.acc_sent && !longitudinal) || (mz2.speed_motion != mz2.wheel_motion)) {
    mazda_gen2_disarm();
  }
  if (!longitudinal || !resume) {
    mz2.res_edge = false;
  }
  mz2.request_seen = enabled && mz2.engaged && controls_allowed;
  mz2.request_ts = now;
  mz2.lateral = lateral;
  mz2.longitudinal = longitudinal;
  mz2.resume = resume;
}

static void mazda_gen2_rx(const CANPacket_t *msg) {
  const uint32_t now = microsecond_timer_get();
  if (msg->addr == 0x24BU) {
    const int torque = to_signed(((uint32_t)msg->data[0] << 8) | msg->data[1], 16);
    update_sample(&torque_driver, torque);
    mz2.driver_override = SAFETY_ABS(torque) > 1400;
  } else if (msg->addr == 0x09FU) {
    mz2.brake_fast = (msg->data[7] & 8U) != 0U;
  } else if (msg->addr == 0x43FU) {
    mz2.brake_slow = (msg->data[5] & 4U) != 0U;
  } else if (msg->addr == 0x202U) {
    gas_pressed = (msg->data[4] != 0U) || ((msg->data[5] & 0xC0U) != 0U);
  } else if (msg->addr == 0x217U) {
    mz2.speed_motion = (((uint32_t)msg->data[4] << 8) | msg->data[5]) > 10U;
  } else if (msg->addr == 0x215U) {
    mz2.wheel_motion = false;
    for (int i = 0; i < 8; i += 2) {
      const int wheel = ((uint32_t)msg->data[i] << 8) | msg->data[i + 1];
      mz2.wheel_motion |= SAFETY_ABS(wheel - 10000) > 10;
    }
  } else if (msg->addr == 0x228U) {
    const uint8_t gear = (msg->data[4] >> 1) & 0xFU;
    mz2.drive = (gear >= 1U) && (gear <= 6U);
  } else if (msg->addr == 0x09DU) {
    mz2.cancel = (msg->data[0] & 0x20U) != 0U;
    const bool pressed = (msg->data[0] & 4U) != 0U;
    if (pressed && !mz2.res_pressed && mz2.engaged && mz2.stopped && (safety_get_ts_elapsed(now, mz2.stop_ts) >= 500000U)) {
      mz2.res_ts = now;
      mz2.res_edge = true;
    }
    mz2.res_pressed = pressed;
  } else if (msg->addr == 0x220U) {
    for (int i = 0; i < 7; i++) {
      mz2.stock[i] = msg->data[i];
    }
    mz2.stock_enabled = (msg->data[2] & 4U) != 0U;
    mz2.stock_ts = now;
    mz2.stock_available = true;
  } else if (msg->addr == 0x44AU) {
    const uint8_t cruise = (msg->data[0] >> 4) & 7U;
    acc_main_on = (cruise == 1U) || (cruise == 2U) || (cruise == 4U);
    cruise_engaged_prev = cruise == 2U;
    if (cruise != 2U) {
      mazda_gen2_disarm();
      mz2.ready = (cruise == 1U) && mazda_gen2_clear();
    } else if (mz2.ready) {
      mz2.ready = false;
      mz2.engaged = mazda_gen2_clear() && mz2.stock_enabled;
      controls_allowed = mz2.engaged;
      mz2.request_ts = now;
    } else {
      // A persistent enabled frame cannot re-arm after an override or fault.
    }
  } else {
    // 0x082 participates in RX timing only.
  }

  brake_pressed = mz2.brake_fast || mz2.brake_slow;
  vehicle_moving = mz2.speed_motion || mz2.wheel_motion;
  if (vehicle_moving || !mazda_gen2_fresh()) {
    mz2.stopped = false;
    mz2.res_edge = false;
  } else if (!mz2.stopped) {
    mz2.stopped = true;
    mz2.stop_ts = now;
  } else {
    // Preserve the first stationary observation.
  }
  const bool expired = mz2.engaged && (safety_get_ts_elapsed(now, mz2.request_ts) > 30000U);
  if (expired || ((mz2.ready || mz2.engaged) && (!mazda_gen2_clear() || (mz2.engaged && (!mz2.stock_enabled || !controls_allowed))))) {
    mazda_gen2_disarm();
  }
}

static void mazda_gen2_optional_rx(const CANPacket_t *msg) {
  // Conflicting layouts and malformed copies cannot refresh or coexist with good data.
  bool conflict = (msg->bus >= 3U) || (msg->addr == 0x249U) || (msg->addr == 0x24AU) ||
                  ((msg->bus == 2U) && (msg->addr == 0x243U));
  for (unsigned int i = 0U; i < RX_CHECKS_LEN(mazda_gen2_rx_checks); i++) {
    if (msg->addr == mazda_gen2_rx_checks[i].msg[0].addr) {
      rx_status[i] = (RxStatus){0};
      conflict = true;
    }
  }
  if (conflict) {
    mz2.stopped = false;
    mazda_gen2_disarm();
  }
}

static bool mazda_gen2_steer(const CANPacket_t *msg, uint32_t now) {
  const TorqueSteeringLimits limits = {
    .max_torque = 8000, .max_rate_up = 45, .max_rate_down = 80, .max_rt_delta = 1688,
    .driver_torque_allowance = 1400, .driver_torque_multiplier = 5, .type = TorqueDriverLimited,
  };
  const int request = to_signed(((uint32_t)msg->data[0] << 8) | msg->data[1], 16);
  bool valid = mz2.lateral && (msg->data[2] == 0x27U) && (msg->data[3] == 0x10U) &&
               (msg->data[4] == 0U) && (msg->data[5] == 0U) && (msg->data[6] == mz2.counter) &&
               (!mz2.steer_sent || (safety_get_ts_elapsed(now, mz2.steer_ts) >= 10000U));
  if (valid) {
    valid = !steer_torque_cmd_checks(request, -1, limits);
  }
  if (valid) {
    mz2.steer_ts = now;
    mz2.steer_sent = true;
    mz2.counter = (mz2.counter + 1U) & 0xFFU;
  }
  return valid;
}

static bool mazda_gen2_acc(const CANPacket_t *msg, uint32_t now) {
  const LongitudinalLimits limits = {.min_accel = 1300, .max_accel = 2400, .inactive_accel = 2000};
  const int accel = mazda_gen2_accel(msg);
  const bool hold = (msg->data[6] & 2U) != 0U;
  const bool resume = (msg->data[6] & 0x40U) != 0U;
  const uint32_t stopped_us = safety_get_ts_elapsed(now, mz2.stop_ts);
  const bool can_resume = mz2.stopped && (stopped_us >= 500000U) && mz2.res_edge && mz2.resume &&
                          (safety_get_ts_elapsed(now, mz2.res_ts) < 500000U);
  const bool must_hold = mz2.stopped && (stopped_us >= 500000U) && (stopped_us < 6000000U) && !resume;
  bool valid = mz2.longitudinal && get_longitudinal_allowed() && mz2.stock_enabled && mz2.stock_available &&
               (safety_get_ts_elapsed(now, mz2.stock_ts) <= 20000U) &&
               (!mz2.acc_sent || (safety_get_ts_elapsed(now, mz2.acc_ts) >= 20000U)) &&
               !longitudinal_accel_checks(accel, limits) && (hold == must_hold) &&
               (!resume || can_resume) && (!mz2.stopped || resume || (accel <= 2000));
  static const uint8_t edit_mask[] = {0U, 0U, 0x01U, 0xFFU, 0xE0U, 0U, 0x42U};
  for (int i = 0; i < 7; i++) {
    valid = valid && (((msg->data[i] ^ mz2.stock[i]) & ~((uint32_t)edit_mask[i])) == 0U);
  }
  if (valid) {
    mz2.acc_ts = now;
    mz2.acc_sent = true;
    mz2.stock_available = false;
  }
  return valid;
}

static bool mazda_gen2_tx(const CANPacket_t *msg) {
  const uint32_t now = microsecond_timer_get();
  const bool live = mz2.request_seen && (safety_get_ts_elapsed(now, mz2.request_ts) <= 30000U);
  if (!live || !mazda_gen2_clear() || (mz2.speed_motion != mz2.wheel_motion)) {
    mazda_gen2_disarm();
  }
  bool valid = controls_allowed && mz2.engaged && acc_main_on && mz2.stock_enabled && (msg->fd == 0U) && (msg->extended == 0U) &&
               (msg->returned == 0U) && (msg->rejected == 0U) && (mazda_gen2_checksum(msg) == mazda_gen2_get_checksum(msg));
  if (valid && msg_matches(msg, 0x249U, 1U, 8U)) {
    valid = mazda_gen2_steer(msg, now);
  } else if (valid && msg_matches(msg, 0x220U, 2U, 8U)) {
    valid = mazda_gen2_acc(msg, now);
  } else {
    valid = false;
  }
  return valid;
}

static safety_config mazda_gen2_init(uint16_t param) {
  static const CanMsg tx[] = {
    {0x249, 1, 8, .check_relay = true, .check_relay_immediately = true},
    {0x220, 2, 8, .check_relay = true, .check_relay_immediately = true},
  };
  mz2 = (MazdaGen2State){0};
  mazda_gen2_disarm();
  safety_config cfg = {.disable_forwarding = true};
  if ((param == 2U) && (alternative_experience == 0)) {
    cfg = BUILD_SAFETY_CFG(mazda_gen2_rx_checks, tx);
    // No relay/forwarding strategy is validated for real hardware.
    cfg.disable_forwarding = true;
  }
  return cfg;
}

static const safety_hooks mazda_gen2_hooks = {
  .init = mazda_gen2_init,
  .rx = mazda_gen2_rx,
  .optional_rx = mazda_gen2_optional_rx,
  .tx = mazda_gen2_tx,
  .get_checksum = mazda_gen2_get_checksum,
  .compute_checksum = mazda_gen2_checksum,
  .get_quality_flag_valid = mazda_gen2_quality,
};
