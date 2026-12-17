# Mazda3 Gen2 torque interceptor on StarPilot stable

**Engineering review only.** This layer covers one recorded automatic 2019 Mazda3 firmware set and the three-bus TI-family layout associated with the prior comma 3 (tici) fork. No vehicle output is enabled. The opening question for review is whether the two independently checked candidate messages match the intended integration under each control and fault condition.

## Sources

| Role | Immutable reference | Use |
| --- | --- | --- |
| Stable base | [StarPilotHQ/StarPilot `ca8a590`](https://github.com/StarPilotHQ/StarPilot/commit/ca8a590ed6604506f637db6b032aae300d2e7d1f) | Retain the base history, controller APIs, stock Mazda and AOL, Panda dispatcher and bundled Scarab model. |
| Current donor | [MoreTore/openpilot `59b8fe1`](https://github.com/MoreTore/openpilot/tree/59b8fe125400d3ab066094ce3305bafe6cc09ba7/opendbc_repo/opendbc/car/mazda) | Gen2 behavior, geometry, calibration, signal definitions and message encoders. |
| Earlier donor | [MoreTore/openpilot `c183c4c`](https://github.com/MoreTore/openpilot/tree/c183c4c2535ce4a39d0459265bb83d37e10e19c3/opendbc_repo/opendbc/car/mazda) | Historical provenance recorded by the fork. |
| Previous fork | [`714122b` and its patch ledger](https://github.com/alanzchen/openpilot/blob/714122bd20a5155ccf40737af11e67579956c8dd/mazda-ti/PATCHES.md) | Target configuration, recorded firmware from `03155ba`, exclusions and outstanding findings H1, M1 and H2. |
| Passive review | [PR #8](https://github.com/alanzchen/openpilot/pull/8) at [`0455a67`](https://github.com/alanzchen/openpilot/commit/0455a6738927d4530c4d6f2d85f481650cf5a813) | Firmware fixture and passive regression reference only. Separate branch and review. |

The donor and previous fork share the 2019 DBC, Mazda CAN helpers, state and safety header. Their controller and interface differ. The only whole donor file carried here is [`mazda_2019.dbc`](../opendbc_repo/opendbc/dbc/mazda_2019.dbc), Git blob `c683af6cb7ea968c4abdcb5c5dfbebaf8c1aaabb`. The remaining changes adapt behavior to stable. The original ledger remains the source for earlier branch history.

## What runs where

1. Normal startup uses stable `card.Car`, `get_car`, Mazda `CarInterface` and the three-bus decoder. Gen2 selects `passive`, `dashcamOnly` and a single `noOutput` safety config with parameter zero. PCM cruise control, alpha longitudinal, active longitudinal and auto-resume remain off. No stock Mazda dashboard, BSM or always-on lateral permissions are borrowed.
2. Only an explicit host [replay](../openpilot/tools/replay/mazda_ti.py) configures candidate generation. It rebuilds parameters from identity evidence and runs [stable torque and longitudinal control](../openpilot/starpilot/car/mazda/review.py) from recorded planner targets. It discards recorded actuator values, safety grants and tuning. Both axes default off. There is no device toggle.
3. [CarController](../opendbc_repo/opendbc/car/mazda/carcontroller.py) always reports zero applied actuators and returns an empty CAN list for Gen2. The replay caller reads computed candidates separately. Only the host `libsafety` test harness can select [the Gen2 policy](../opendbc_repo/opendbc/safety/modes/mazda_gen2.h). It uses the real safety RX and TX dispatcher. It has no forwarding route.
4. Production `SAFETY_MAZDA` still uses stable's unmodified Mazda and stock AOL hooks at parameter zero. The dispatcher rejects every nonzero Mazda word before Panda can select the intercept relay. Its local fallback is `noOutput`. Panda's existing invalid-mode handling then selects `silent`. No Gen2 mode is registered in either board configuration.

## Behavior map

| Area | Retained | Changed or deferred |
| --- | --- | --- |
| Discovery | The engine, automatic gearbox, camera, EPS, radar and ABS versions include their recorded 24-byte padding. | A diagnostic topology only selects a query bus. In the common discovery path, take the first permitted read before allocating the Hyundai variant tables. This protects the initial Mazda and Volvo evidence from allocation pauses while preserving the 120 ms budget and the 24-read limit. TI evidence requires the exact non-logging Mazda set on bus 0 and all 11 eight-byte streams below. Missing, conflicting, forced, cached or fuzzy identity cannot grant live TI classification. Release and docs mode do not assign it. A log can establish replay evidence only. |
| TI | Bus 1 `0x24B` signed driver torque, four CPU states and violation bytes. Optional `0x74B/0x74C` diagnostics stay separate. | All four states must be 3 with zero violations for the host model. RUN=3 comes from the older TI enum. The TI2 mapping, version, fault latch, ramp and watchdog behavior remain unconfirmed. A missing, stale or unhealthy primary report inhibits review and raises a temporary steering fault. |
| State | Steering, wheel speeds, vehicle speed, gas, automatic gear, turn lamps, buttons, units and cruise. | Use DBC steering rate and compare both brake sources and the fast inverse bit. Compare wheel and speed standstill. Treat gas override separately. Door, belt and permanent EPS fault signals are unknown. Default cereal values for those fields cannot certify vehicle readiness. |
| Lateral | Donor sigmoid plus linear torque curve, inverse, limits of 8000, increments 45/80 and driver allowance 1400 with multiplier 5. Stable tuning data is scoped to the new platform. | Apply stable's torque limiter. Driver override revokes both axes. Host policy also checks real-time delta, layout, counter, rate and checksum. No Gen1 torque path or standstill steering entitlement is enabled on device. |
| ACC | `2000 + 200 × acceleration`, 50 Hz, 0.35 s delay, stop acceleration −0.5, integral gain 0.1 and a 0.1 s blend filter. | Require explicit longitudinal intent, one fresh enabled stock template per candidate and a raw range of 1300 through 2400. Preserve every unedited bit. A stock request outside this review envelope inhibits both axes. No background rewrites of stock ACC. |
| Stop and resume | Model hold from 0.5 s until 6 s and a resume interval of at most 0.5 s. | Require a new physical RES edge after 0.5 s, a simultaneous host request and a plan permitting motion. Only the modeled longitudinal input can release the stop. The observed standstill remains intact. Gas, override, held buttons and recorded stock resume bits cannot initiate resume. |
| Configuration | Lateral, StarPilot ACC and blended ACC can be evaluated independently. | Replace the old shared-memory `CEStatus` dependency with recorded `selfdriveState.experimentalMode` for replay. Reset the blended PID on a rising edge. Equivalence to the old conditional mode is unverified. No old Params paths, global control hooks or UI switches. |
| Fault handling | Cruise-aware operation with an independently checked native policy. | READY must follow all required inputs. ENABLED must follow READY and an enabled stock ACC sample. A later packet in the same batch cannot retroactively qualify an edge. Cancel, brake, gas, driver override, invalid data, expired intent or withdrawal of an active axis prevents implicit re-entry. The 30 ms intent watchdog and source deadlines are review assumptions. |

### Required inputs and candidate boundaries

| Bus | Eight-byte RX addresses | Maximum age in ms, in the same order |
| --- | --- | --- |
| 0 | `082 09D 09F 43F 220 44A` | 100, 200, 100, 150, 60, 250 |
| 1 | `24B` | 60 |
| 2 | `202 215 217 228` | 60, 100, 120, 200 |

The host checks `0x249` on bus 1 at up to 100 Hz and `0x220` on bus 2 at up to 50 Hz. The latter must use a stock source no older than 20 ms. Both checksums cover the first seven bytes, with seeds `0x53` and `0x2A` respectively. Unknown checksum or counter semantics on other inputs remain unresolved. Conflicting destinations, wrong buses, multiple Pandas, malformed frames and host echoes cannot supply missing evidence.

## Findings and exclusions

- **H1** — The donor's unchecked Gen2 ACC allowlist is excluded. The host checks engagement, independent intent, acceleration, source bytes, cadence, hold and resume. The production Mazda and no-output modes reject both candidate frames. Physical ACC handover, brake priority and failover are unverified.
- **M1** — Main is derived from the documented cruise states 1, 2 and 4. Only 2 can engage after state 1. Gen2 has no AOL permission.
- **H2** — Gen1 TI and its unbounded torque allowlist are excluded. The supported factory Mazda paths remain separate.
- **Hardware gaps** — No new ignition heuristic for `0x274`, relay cutover, forwarding policy, device intent channel or firmware rollout. There is no identified vehicle route for this configuration. Other model years, transmissions, radar interceptors, Gen1 TI and Gen3 require separate evidence.
- **Provenance** — No donor controlsd or drive-helper replacement, developer UI or Galaxy changes, upload defaults, browser/Firefox changes, udev workaround, device rebuild tooling, prebuilt binaries, AGNOS artifacts or weight import.

See [validation and replay](VALIDATION.md) for reproducible checks and remaining limits.
