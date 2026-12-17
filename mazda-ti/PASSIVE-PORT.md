# Mazda3 Gen2 passive interface candidate

Base: StarPilotHQ/StarPilot stable ca8a590ed6604506f637db6b032aae300d2e7d1f.
Reference: alanzchen/openpilot mazda-starpilot-ti 714122bd20a5155ccf40737af11e67579956c8dd.

This is an isolated engineering candidate, not a replacement for the Mazda/TI branch or a road-ready build. It restores identification for the recorded 2019 Mazda3 firmware and translates a small set of receive-only signals using the current opendbc interface. Only the five decoded messages are in the candidate DBC. The platform does not advertise driver assistance; the interface selects noOutput and the controller produces no frames even when invoked directly. Factory Gen1 paths remain untouched.

No Panda firmware, prebuilt binaries, device deployment, gaze preferences, TI command path, acceleration or braking controls were carried over. The previous port's unresolved safety findings are not fixed by this change. Synthesized receive frames do not establish real-car compatibility.

Run the focused host check from opendbc_repo with pytest and opendbc dependencies installed:
`PYTHONPATH="$PWD:$PWD/.." python -m pytest -q opendbc/car/mazda/tests/test_mazda3_passive_port.py opendbc/car/mazda/tests/test_blind_spot.py opendbc/car/mazda/tests/test_cx5_eps_swap.py opendbc/car/mazda/tests/test_normal_discovery.py opendbc/car/mazda/tests/test_stock_aol_pause.py opendbc/car/mazda/tests/test_stock_cancel_events.py`

Before considering a separate actuation change, review the original Mazda/TI safety findings, prove fail-closed behavior in the native regression environment, and verify the receive-only interface with authorized replay for the exact configuration. This candidate adds no control-enable switch.
