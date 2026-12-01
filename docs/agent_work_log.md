## 2026-12-01 - Keep remote EMG streams connected

### Request
The monitor sometimes lost the EMG streams while the EMG recorder on the lab PC kept working. Review and stabilize reception.

### Changes
- `src/lsl_monitor/lsl.py`: an outlet that was delivering and then drops is retried immediately instead of being locked out for 2 to 30 s. Backoff now applies only to outlets that cannot be opened or never deliver, capped at 5 s.
- `src/lsl_monitor/lsl.py`: stall watchdog. A regular-rate inlet silent for `max(5, 3 x inactive_after_seconds)` s is closed and reopened (`recover=False` means liblsl runs no watchdog of its own). Marker streams are exempt.
- `src/lsl_monitor/lsl.py`: `open_stream` and `info` timeouts raised from 1 s to 5 s for cross-PC connections.
- `src/lsl_monitor/model.py`: reconnecting with an unchanged channel layout keeps the samples already shown.
- `src/lsl_monitor/cli.py`: connection events are logged with timestamps to stderr; `--log-file PATH` also writes them to a file.

### Validation
- `python -m pytest -q --basetemp .pytest_tmp`: 91 passed. The new stall and no-backoff regression tests fail on the previous worker.
- `ruff check` on the changed files passes. The pre-existing E731 in `layout.py` is untouched.
- Live pylsl 1.17.7 check on one PC: connect, outlet destroyed (`LostError` logged), replacement outlet attached about 4 s later.

### Limitations or unresolved issues
- Not yet run against the real Xtrodes outlets on the lab LAN. The EMG nominal rate and `source_id` are unverified.
- `StreamBuffer.snapshot` copies the full buffer under its lock on every GUI refresh: about 25 ms per 16-channel stream at 4 kHz (about 4 ms at 500 Hz). At high rates this starves the worker threads and can look like an inactive stream. A numpy ring buffer would fix it; deferred until the EMG rate is known.

### Fallbacks
- None.

## 2026-08-03 17:32 - Match experiment streams without source IDs

### Request
Allow the full experiment monitor configuration to find streams without requiring an exact LSL source ID, while retaining runtime selection when multiple outlets match.

### Changes
- Modified `json/experiment_monitor_full.json`.
- Replaced shared `identity` rules with explicit LSL `name` rules.
- Corrected each configured LSL `type` and the `MotorControlMarkers` outlet name to match the live producers.
- Kept the internal monitor stream IDs unchanged and omitted source IDs so the existing duplicate-stream chooser remains applicable.

### Validation
- Ran configuration validation: valid configuration with 8 configured streams.
- Queried live LSL discovery and confirmed each of the 8 configured entries currently resolves to exactly one expected outlet.
- Ran `python -m pytest tests/test_config.py tests/test_lsl.py -q --basetemp .pytest_tmp`: 22 passed.
- An initial test run reported 3 setup errors because the sandbox could not access the default pytest temporary directory; rerunning with a workspace-local base temporary directory passed all tests.

### Limitations or unresolved issues
- Live uniqueness reflects the outlets visible during validation. If multiple outlets later share the same name and type, the existing runtime chooser will require the user to select one.

### Fallbacks
- None.
