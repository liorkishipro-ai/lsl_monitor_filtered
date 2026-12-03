## 2026-12-01 - Filter EMG channels

### Request
Add 50/100/150/200 Hz notch and 25-249 Hz band-pass filtering to the EMG channels, keeping the spectral view raw.

### Changes
- New stream-level `filter` block (`notch_hz`, `notch_q`, `bandpass_hz`, `bandpass_order`) and view-level `filtered` flag, in the schema, `config.py`, and the README.
- `src/lsl_monitor/filters.py`: one SOS cascade (scipy `iirnotch` per notch plus a Butterworth band-pass) designed at connect time from the nominal rate. `StreamFilter` keeps state across chunks, starts settled on the first sample (no DC-offset transient), and holds the last finite value across NaN samples so a gap does not poison later output.
- The worker filters the selected channels as they arrive. The buffer stores raw and filtered copies. `MonitorWindow` hands each panel one or the other; `psd` and `spectrogram` default to raw.
- A filter that cannot be built (frequency at or above Nyquist, irregular rate, marker stream) leaves raw samples visible and shows `FILTER OFF: <reason>` in the stream status.
- The designer keeps a hand-set `filtered` flag when a view is edited.
- New dependency: `scipy`.
- Local, gitignored `json/emotions-monitor.monitor.json`: filter added to EMG_1 and EMG_2, traces `filtered: true`, psd `filtered: false`.

### Validation
- `python -m pytest -q --basetemp .pytest_tmp`: 104 passed (13 new in `tests/test_filters.py`). The NaN and designer tests were seen failing with their fixes removed.
- `ruff check` on the changed files passes.
- `lsl-monitor json/emotions-monitor.monitor.json --validate`: valid, 8 streams.
- Live pylsl check at 500 Hz × 16 ch, signal 3000 DC + 100 at 50 Hz + 10 at 80 Hz: filtered output has mean 0.0, 50 Hz 0.00, 80 Hz 9.95. Raw is unchanged.

### Limitations or unresolved issues
- The filter is causal, so filtered traces carry the IIR phase delay. Zero-phase filtering is not possible on live data without delaying the display.
- The EMG nominal rate of 500 Hz is inferred from the 249 Hz edge and not yet confirmed on the lab outlets. The connect log line reports it.
- The designer preview draws unfiltered mock data and has no control for `filter`/`filtered`. Both are edited in the JSON.

### Fallbacks
- None.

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

## 2026-12-03 - Add session progress panel and per-trial marker filter

### Request
Add a monitor configuration tailored to the voiceless_they experiment, a progress bar showing trial n / total, and a marker list with one annotation per trial instead of every marker.

### Changes
- Added `src/lsl_monitor/annotations.py`: parses lsl-json-annotation-guide JSON markers (cached per marker), fills `marker_label` templates, and reads session progress from the newest trial start.
- Added the `progress` view type (`trial_total`, `block_total`, `trial_event`, `trial_field`) to the schema, `ViewConfig`, `views.ProgressPanel`, and the designer.
- Added `marker_events` and `marker_label` to `markers` views. Without them the roll is unchanged.
- The designer preview and mock snapshots now emit JSON trial markers for streams with a progress panel or a filtered roll.
- Added `json/voiceless-they.monitor.json`. It is untracked: `.gitignore` re-includes configs by name only.
- Documented the panel, the filter fields, and how to run the voiceless_they monitor in `README.md`.

### Validation
- `uv run python -m pytest -q`: 128 passed (18 new tests in `tests/test_annotations.py` and `tests/test_designer.py`).
- `uv run ruff check src tests`: only the 2 existing `E731` errors in `layout.py` remain.
- `uv run lsl-monitor json/voiceless-they.monitor.json --validate`: valid, 5 streams.
- Replayed two real voiceless_they `_events.csv` files (autopilot 2026-12-02, sub-pilot 2026-11-29) through the parser. Progress and one row per trial matched the task's own trial numbers, conditions, words, `n_trials`, and its cancelled session end.

### Limitations or unresolved issues
- No recorded session contains `rest_period` markers, so the rest state is tested only on synthetic markers.
- `trial_total` comes from the config, so short runs read e.g. `4 / 240`.
- Trial rows are stamped at fixation onset, before the word appears.
- Hebrew rendering in the trial list was not checked on screen; the offscreen renderer has no fonts.

### Fallbacks
- None.
