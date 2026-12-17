# Validation and offline replay

This source review uses one known firmware fingerprint and synthetic CAN and cereal data. It contains no vehicle recording. Passing these checks cannot establish TI2 hardware compatibility, real-time performance on a comma 3, or suitability for vehicle use.

## Reproduce on a development host

Use a disposable Linux checkout with Python 3.12, the project's host build dependencies, a C/C++ compiler and Git. The normal environment setup for the Python dependencies is `uv sync --frozen --all-extras`. Keep generated native libraries out of the review diff. Use the current host architecture even if the stable tree contains prebuilt ARM artifacts.

```sh
source .venv/bin/activate
export PYTHONPATH="$PWD:$PWD/opendbc_repo:$PWD/msgq_repo:$PWD/rednose_repo:$PWD/teleoprtc_repo:$PWD/jetlink_repo:$PWD/tinygrad_repo"
scons --minimal -j4 openpilot/common/libparams_c.so msgq_repo/msgq/_ipc.so \
  msgq_repo/msgq/visionipc/_visionipc.so opendbc_repo/opendbc/can/_raw_value.so \
  panda/tests/libpanda/libpanda.so
(
  cd opendbc_repo
  python -m pytest -q opendbc/car/mazda/tests opendbc/safety/tests/test_mazda*.py \
    opendbc/safety/tests/test_release_build.py ../openpilot/starpilot/car/mazda/tests \
    ../openpilot/starpilot/aol/tests/test_mazda*.py ../panda/tests/test_mazda_relay_fallback.py
  python -m pytest -q opendbc/car/tests/test_car_interfaces.py opendbc/car/tests/test_lateral_limits.py \
    opendbc/car/tests/test_fw_fingerprint.py opendbc/car/tests/test_can_fingerprint.py \
    opendbc/car/tests/test_docs.py opendbc/car/tests/test_platform_configs.py \
    opendbc/car/tests/test_routes.py opendbc/can/tests
  python -m pytest -q opendbc/car/*/tests/test_*discovery*.py opendbc/car/*/tests/test_*topology*.py \
    opendbc/car/mazda/tests/test_gen2.py::test_shared_probe_receives_before_variant_allocation
  python -m pytest -q ../panda/tests/usbprotocol ../panda/tests/test_power_save_reinit.py \
    ../panda/tests/test_mazda_relay_fallback.py
)
```

Keep `HITL` unset. The source-pinned safety runner accepts one gate and a new output directory per invocation. Use isolated checkouts for independent builds. The replay-only policy is included in the static analysis translation unit and excluded from the board registry. The Panda host suite uses temporary build fixtures with the repository's public development test key.

```sh
.venv/bin/python tools/ci/run_safety_qualification.py --gate coverage --output /tmp/mazda3-coverage
.venv/bin/python tools/ci/run_safety_qualification.py --gate opendbc-misra --output /tmp/mazda3-opendbc
.venv/bin/python tools/ci/run_safety_qualification.py --gate panda-misra --output /tmp/mazda3-panda
.venv/bin/python tools/ci/run_safety_qualification.py --gate panda-host --output /tmp/mazda3-panda-host
.venv/bin/python tools/ci/run_safety_qualification.py --gate mutation-list --output /tmp/mazda3-mutation-list
```

## Exercise a local segment

```sh
python -m openpilot.tools.replay.mazda_ti /path/to/rlog.zst --lateral --longitudinal blended
```

The CLI reads one local raw, bzip2 or zstd cereal segment. Both axes default off. Use `--lateral` for torque and `--longitudinal starpilot` or `--longitudinal blended` for ACC. No network reader, device, log upload, live service or user parameter is needed.

The segment must contain a valid firmware-identified automatic Mazda3 `carParams`, unambiguous CAN evidence in the first second, and `carControl` cycles. Replay needs current `selfdriveState`, plus `vehicleParameters` and `controlsState.desiredCurvature` for lateral or `longitudinalPlan` for longitudinal. Inputs are associated by monotonic timestamp. The replay rejects mixed identities and invalid clocks and never borrows future planner samples. A passive-only log may intentionally provide no eligible cycles.

The JSON result counts input cycles, inhibited cycles, accepted steering and ACC candidates and native rejections. A requested axis with zero accepted frames or any native rejection exits nonzero. An identity or file error also fails the run. Counts represent different units and can overlap. In the synthetic 13-cycle CLI test, READY precedes 12 active cycles, giving 12 steering and 6 ACC candidates, 1 inhibited cycle and 0 rejections. With both axes off the same data gives 13 inhibited cycles.

## Evidence from this revision

| Check | Result and scope |
| --- | --- |
| Startup | `test_gen2_entry.py` calls `card.main()` and `controlsd.main()` with the host `tici` replay identity. It exercises `Car()`, `get_car`, `Car.step()`, Params, msgq, actual controls initialization and publication. The test bounds the service loops and simulates scheduling, transport and ECU replies. It feeds the six firmware versions, normal frames and a TI violation. Release, AOL and alpha-long settings cannot produce `sendcan` or nonzero applied outputs. |
| Donor encoding | The pinned donor's three pure encoder and checksum functions from `mazdacan.py` (blob `9c4dfba6960cdff18203bfc206ba0642103f0160`) and its CAN packer (blob `efc1c81763c4d6e84be2b2ae62536c06de05b552`) were compared against this implementation using the same DBC and stable DBC parser. All 16,001 integer torque values and 3,303 known-field ACC vectors matched on address, bus and bytes. The test suite pins both stream digests, independent wire examples and opaque-bit preservation. |
| Control and faults | Real stable torque and longitudinal controllers, disabled axes, stale inputs, malformed frames, brake disagreement, CPU faults, manual overrides, filter reset, command withdrawal, timer wrap, stopped hold and constrained physical resume. The native dispatcher independently checks command limits, checksums, incoming evidence, relay faults, counters and cadence. |
| Input ordering | With seed 201903, 30 single-READY permutations lacked some prior evidence and remained inhibited. All 30 two-READY and 30 timing-jitter trials ran. Of 30 transitions from disabled stock ACC, 14 had timely stock evidence and 16 remained inhibited. Zero emitted candidates were rejected. Separate regressions move each required non-cruise input after the edge and test late recovery after an override. |
| Mazda, AOL and release | 1,027 passed, 5 skipped. The skips are stock generic cases for regeneration, a second speed source and a steering request bit. |
| Cross-platform regression | 1,587 passed, 129 skipped across CAN, car interfaces, steering limits, firmware, legacy fingerprints, platform configuration, documentation and route accounting. The skips include mock, generic and unequipped cases. |
| Shared discovery | 3,461 passed across the discovery and topology suites, including both allocation-delay regressions. |
| Native safety | The source-pinned coverage gate passed. The repository collected 7,098 unittest methods, suppressed 1,194 at the class or module level and ran 5,904 including 527 skips. All 3,715 required pytest cases passed. gcovr reported 12,136 of 12,136 executable lines, including 183 of 183 in `mazda_gen2.h`, 42 of 42 in `mazda.h`, 146 of 146 in `mazda_stock_aol.h` and 334 of 334 in `safety.h`. This measures line coverage only. |
| Static analysis | Both `opendbc-misra` and `panda-misra` passed with cppcheck 2.21.0 in debug and release. The Panda gate builds H7. Both checkouts matched the reviewed C sources byte for byte. |
| Panda host | 17 USB protocol, power-save and relay tests passed. A fake board exercised the actual selector and every nonzero 16-bit Mazda word with and without stock AOL in F4 and H7 host configurations, both debug and release. The actual USB decoder rejected both candidate frames in all 28 split positions and all four tested safety configurations, leaving all TX queues empty. The source-pinned `panda-host` gate passed with 18 successful tests and 34 hardware-only skips. The 52 tests included three MISRA mutation checks. |
| ARM compilation | F4 and H7 main and bootstub ELF targets linked locally in debug and release configurations with GCC 13.2.1. No review-policy symbol occurred in a board image. The same linker message about `.data` changing to PROGBITS appeared on the pinned base. No firmware was published or flashed. |
| AArch64 emulation | QEMU 10.0.13 ran CPython 3.12.13 under a host `tici` profile. A clean source copy and locked ARM64 wheels were used with a cross-compiled CAN decoder, Params, msgq, VisionIPC and debug and release safety libraries. All 466 tests passed together, including 425 Gen2 car and native checks and 41 service-entry and control-replay tests with the nested CLI. The CLI was also run directly on a 13-cycle zstd segment with both axes and with neither, and on a READY-only segment. Counts and exit codes matched the host. |
| Source integrity | All changed Python files passed Ruff and `ty`, including `ty check openpilot`. The 33 reviewed files passed the spelling, file size, shebang and indentation checks where applicable. The factory Mazda safety and stock AOL headers remain byte-identical to stable. The two bundled Scarab chunks matched the catalog and manifest, 85,979,859 combined bytes with SHA-256 `84905ee2bbbbb0429b8a1dec1becdd49e0c766dc0139642e291da1ff17e9b019`. No model, board source, prebuilt object, AGNOS file or release setting is part of the diff. |

The x86-64 host used CPython 3.12.16 with frozen dependencies and native extensions. The cloud host denies creation of an AF_UNIX datagram log socket. The host test process removed only the IPC logging handler when necessary. No vehicle logic, native safety assertion, coverage threshold or repository logger was changed. Test groups overlap and must be reported separately. Two existing Hyundai cancel tests warned about an already serialized Cap’n Proto message. Two EV9 cases first exceeded their 35 s C++ compilation deadline while other builds were active. The complete gate passed on a separate run with the original deadline. QEMU reported the Cap’n Proto root-directory file descriptor workaround. A full repository mutation campaign was outside this validation.

### Pre-query timing

An early full discovery run failed the V60 fixture. The fixture passed alone and the stable control checkout passed all 3,459 original discovery and topology cases. A call trace on the candidate captured 127.76 ms of Python garbage collection during variant table allocation inside a 120 ms pre-query window. The shared probe returned with zero reads, so the simulated diagnostic mux entered the generic path.

The regression introduces a reproducible 128 ms allocation delay for both Mazda3 and V60 layouts. Both failed on the original ordering with zero reads. The shared probe now obtains the first packet after checking the deadline and before allocating the variant tables. Both fixtures preserve their first packet and make no subsequent read once the deadline expires. The 24-read cap, matching logic, bus selection rules and clock deadline are unchanged. A second trace saw all 142 V60 frames in the first packet. This addresses allocation inside the time window. It cannot guarantee real-time scheduling.

### Targeted native fault injection

The pinned `mutation-list` gate found 17,735 sites across the repository. For a separate experiment, the pinned `mutation.py` helpers `enumerate_sites`, `compile_mutated_library` and `eval_mutant` were applied to all 315 sites in `mazda_gen2.h`. The compiler filter excluded 13 constant-expression sites. After the original passed all 96 debug cases in `test_mazda_gen2.py`, each of the remaining 302 variants ran in an isolated process with the same cases. Assertions caught 271. There were 26 survivors and five process errors (SIGSEGV). These raw counts are unchanged by the following diagnostics.

- Three surviving decisions (driver override, speed and wheel motion) gave identical Boolean outputs over all 65,536 possible inputs per expression in a separate instrumented C test.
- The other 23 survivors were in expansions of `RX_CHECKS_LEN`. In a separate probe of the emitted expressions, 22 kept both loop bounds and the configured RX count at 11. Variant 17641 increased the optional RX loop bound to 12. This is a blind spot in the ordinary assertions.
- The unmodified baseline passed the same short CAN sequence under AddressSanitizer and UBSan. With the deliberate changes enabled individually, the sanitizers reported out-of-bounds access in variant 17641 and in all five process errors. The latter reversed a checksum, wheel or stock-copy loop (17424, 17563, 17599), or changed an array-length division to multiplication (17638, 17727). Only the injected versions produced these findings.

A separate run of the unchanged `test_mazda_gen2.py` passed all 192 debug and release cases with AddressSanitizer and UBSan. A temporary compiler wrapper added `-fsanitize=address` to the normal host build and link flags. Only this test process loaded the compiler's `libasan` with leak detection off. These experiments cover a single header and specific inputs. They do not establish mutation qualification or prove memory safety.

## Evidence still required

- A matching time-aligned three-bus recording with actual control targets, holds, overrides, TI startup and faults. The firmware fixture alone does not supply this.
- Authoritative TI2 CPU state and violation definitions, device identity and version, signal integrity, deadlines, driver override and recovery semantics.
- Independent evidence for permanent EPS faults, belt and door state, physical connection, ignition, relay transitions, forwarding, stock ACC priority and loss-of-control handback.
- A separately authorized hardware validation effort. No C3, real Panda, interceptor or vehicle was attached or operated. No deployment or on-road conclusion follows from these tests.
