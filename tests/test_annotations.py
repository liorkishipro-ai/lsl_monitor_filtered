import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6 import QtWidgets

from lsl_monitor.annotations import (
    SessionProgress,
    format_label,
    parse_annotation,
    session_progress,
)
from lsl_monitor.config import ConfigError, ViewConfig, monitor_config_from_document
from lsl_monitor.model import MarkerEvent, StreamSnapshot
from lsl_monitor.views import (
    MarkerPanel,
    ProgressPanel,
    create_panel,
    marker_entries,
    progress_details,
    progress_fraction,
    progress_headline,
)

# Markers in the format the voiceless_they task sends (lsl-json-annotation-guide
# 0.1.0): one JSON object per sample, start / end pairs, and the container
# hierarchy on every marker.
SESSION = ("session", "ses-1")


def annotation(
    name: str,
    phase: str,
    event_id: str,
    levels: tuple[tuple[str, str], ...] = (SESSION,),
    data: dict | None = None,
    **extra: str,
) -> str:
    return json.dumps(
        {
            "schema_version": "0.1.0",
            "event_uid": f"{name}-{event_id}-{phase}",
            "event_id": event_id,
            "event_type": "stimulus",
            "event_name": name,
            "phase": phase,
            "source": "task_software",
            "hierarchy": [{"level": level, "id": node, "uid": node} for level, node in levels],
            "data": data or {},
            **extra,
        },
        ensure_ascii=False,
    )


def block(number: int, condition: str) -> tuple[tuple[str, str], ...]:
    return (SESSION, ("block", f"block-{number:02d}"), ("condition", condition))


def trial_markers(
    time: float,
    levels: tuple[tuple[str, str], ...],
    in_block: int,
    trial_global: int | str | None,
    word: str,
) -> list[MarkerEvent]:
    trial_id = f"trial-{in_block:03d}"
    data: dict = {"item_id": "i1", "word": word.split()[-1], "prompted_word": word}
    if trial_global is not None:
        data["trial_global"] = trial_global
    inside = (*levels, ("trial", trial_id))
    return [
        MarkerEvent(time, 0, annotation("speech_trial", "start", trial_id, levels, data)),
        MarkerEvent(time, 0, annotation("fixation_cross", "start", "fixation", inside)),
        MarkerEvent(time + 2.0, 0, annotation("fixation_cross", "end", "fixation", inside)),
        MarkerEvent(time + 2.0, 0, annotation("phrase_display", "start", "phrase", inside)),
        MarkerEvent(time + 4.0, 0, annotation("phrase_display", "end", "phrase", inside)),
        MarkerEvent(time + 4.0, 0, annotation("speech_trial", "end", trial_id, levels)),
    ]


def main_session(trials: int = 3) -> list[MarkerEvent]:
    levels = block(2, "fast-hem")
    markers = [
        MarkerEvent(0.0, 0, annotation("recording_session", "start", "ses-1", ())),
        MarkerEvent(
            1.0,
            0,
            annotation(
                "speaking_rate_condition",
                "start",
                "fast-hem",
                levels[:2],
                {"pace": "fast", "n_trials": 30},
            ),
        ),
    ]
    for index in range(trials):
        markers += trial_markers(2.0 + 4.0 * index, levels, index + 1, 31 + index, "They walk")
    return markers


def snapshot_of(markers: list[MarkerEvent], now: float) -> StreamSnapshot:
    return StreamSnapshot(
        stream_id="annotations",
        connected=True,
        active=True,
        message="Connected",
        timestamps=np.array([event.lsl_time for event in markers]),
        samples=np.full((1, len(markers)), np.nan),
        channel_labels=("Channel 1",),
        channel_colors=("#5eead4",),
        nominal_srate=0.0,
        last_sample_lsl_time=markers[-1].lsl_time if markers else None,
        now_lsl_time=now,
        markers=tuple(markers),
    )


def test_only_json_annotation_objects_are_parsed() -> None:
    assert parse_annotation("cue/left") is None
    assert parse_annotation("{not json") is None
    assert parse_annotation('{"no_event_name": 1}') is None
    assert parse_annotation('["speech_trial"]') is None
    parsed = parse_annotation(annotation("speech_trial", "start", "trial-001"))
    assert parsed is not None and parsed["event_name"] == "speech_trial"


def test_label_template_reads_marker_hierarchy_and_data_fields() -> None:
    marker = parse_annotation(trial_markers(0.0, block(1, "slow-hee"), 3, 3, "היא מגיעה")[0].text)
    assert marker is not None

    assert format_label("{trial_global} · {condition} · {prompted_word}", marker) == (
        "3 · slow-hee · היא מגיעה"
    )
    assert format_label("{event_name} {event_id}", marker) == "speech_trial trial-003"
    assert format_label("{block}/{trial_global}", marker) == "block-01/3"


def test_label_template_drops_empty_fields_with_their_separator() -> None:
    practice = parse_annotation(trial_markers(0.0, block(1, "slow"), 2, "", "They read")[0].text)
    assert practice is not None

    assert format_label("{trial_global} · {prompted_word}", practice) == "They read"
    assert format_label("{prompted_word} · {trial_global}", practice) == "They read"
    assert format_label("{a} · {trial_global} · {b}", practice) == "speech_trial"
    assert format_label("{trial_global} ms", practice) == "speech_trial"


def test_marker_filter_keeps_one_row_per_trial_with_its_label() -> None:
    markers = main_session(trials=3)
    snapshot = snapshot_of(markers, now=14.5)

    entries = marker_entries(
        snapshot,
        [0],
        seconds=20.0,
        events=("speech_trial",),
        label="{trial_global} · {prompted_word}",
    )

    assert [text for _, _, text in entries] == [
        "33 · They walk",
        "32 · They walk",
        "31 · They walk",
    ]
    assert [round(age, 3) for age, _, _ in entries] == [4.5, 8.5, 12.5]


def test_marker_filter_hides_plain_text_and_the_unfiltered_roll_is_unchanged() -> None:
    markers = [MarkerEvent(9.0, 0, "cue/left"), *main_session(trials=1)]
    markers.sort(key=lambda event: event.lsl_time)
    snapshot = snapshot_of(markers, now=10.0)

    filtered = marker_entries(snapshot, [0], 20.0, events=("phrase_display",))
    unfiltered = marker_entries(snapshot, [0], 20.0)

    assert [text for _, _, text in filtered] == ["phrase_display phrase"]
    assert len(unfiltered) == len(markers)
    assert unfiltered[0][2] == "cue/left", "unfiltered rows keep the text as sent"


def test_filtered_marker_roll_counts_events_in_its_summary() -> None:
    application = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    view = ViewConfig(
        type="markers",
        marker_events=("speech_trial",),
        marker_label="{trial_global} · {prompted_word}",
    )
    panel = MarkerPanel("markers", view, [0], 12.0)

    panel.update_snapshot(snapshot_of(main_session(trials=3), now=14.5))
    application.processEvents()

    assert panel.texts[0].toPlainText() == "33 · They walk"
    assert panel.summary.text().startswith("2 events in the last 12 s")
    panel.close()


def test_progress_reads_the_newest_trial_and_its_block() -> None:
    progress = session_progress(main_session(trials=3))

    assert progress == SessionProgress(
        status="running",
        trial_number=33,
        trial_in_block=3,
        trials_in_block=30,
        block_id="block-02",
        block_number=2,
        condition_id="fast-hem",
        practice=False,
    )
    assert progress_headline(progress, 240) == "Trial 33 / 240"
    assert progress_details(progress, 8) == "Block 2 / 8 · fast-hem · trial 3 / 30 in block"
    assert progress_fraction(progress, 240) == pytest.approx(33 / 240)


def test_progress_survives_a_rest_far_longer_than_the_marker_roll() -> None:
    markers = main_session(trials=3)
    rest = annotation("rest_period", "start", "rest-block", (SESSION, ("block", "block-02")))
    markers.append(MarkerEvent(20.0, 0, rest))

    progress = session_progress(markers)

    assert progress.status == "rest"
    assert progress.trial_number == 33, "the last trial stays shown through the rest"
    assert progress_details(progress, 8).endswith("REST")

    end = annotation("rest_period", "end", "rest-block", (SESSION, ("block", "block-02")))
    markers.append(MarkerEvent(200.0, 0, end))
    assert session_progress(markers).status == "running"


def test_progress_marks_practice_trials_without_a_session_number() -> None:
    levels = (SESSION, ("block", "practice"), ("condition", "slow"))
    markers = trial_markers(5.0, levels, 4, "", "They swim")

    progress = session_progress(markers)

    assert progress.practice and progress.trial_number is None
    assert progress_headline(progress, 240) == "Practice · trial 4"
    assert progress_fraction(progress, 240) == 0.0


def test_progress_reports_end_abort_and_a_fresh_session() -> None:
    markers = main_session(trials=2)
    ended = markers + [MarkerEvent(30.0, 0, annotation("recording_session", "end", "ses-1", ()))]
    aborted = markers + [
        MarkerEvent(
            30.0,
            0,
            annotation("recording_session", "end", "ses-1", (), terminal_status="cancelled"),
        )
    ]
    restarted = ended + [
        MarkerEvent(40.0, 0, annotation("recording_session", "start", "ses-2", ()))
    ]

    assert session_progress(ended).status == "ended"
    assert progress_fraction(session_progress(ended), 240) == 1.0
    assert session_progress(aborted).status == "aborted"
    fresh = session_progress(restarted)
    assert fresh == SessionProgress()
    assert progress_headline(fresh, 240) == "Waiting for first trial"


def test_progress_ignores_other_channels_and_plain_markers() -> None:
    markers = [MarkerEvent(1.0, 0, "cue/left"), *main_session(trials=1)]
    elsewhere = [MarkerEvent(e.lsl_time, 1, e.text) for e in main_session(trials=2)]

    assert session_progress(markers, positions=[0]).trial_number == 31
    assert session_progress(elsewhere, positions=[0]) == SessionProgress()


def test_progress_panel_shows_trial_count_bar_and_block() -> None:
    application = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    view = ViewConfig(type="progress", trial_total=240, block_total=8)
    panel = create_panel("progress", view, [0], 12.0)
    assert isinstance(panel, ProgressPanel)

    panel.update_snapshot(snapshot_of(main_session(trials=3), now=14.5))
    application.processEvents()

    assert panel.headline.text() == "Trial 33 / 240"
    assert panel.details.text() == "Block 2 / 8 · fast-hem · trial 3 / 30 in block"
    assert panel.bar.value() == round(33 / 240 * panel.bar.maximum())
    panel.close()


def _document(view: dict) -> dict:
    return {
        "streams": [
            {
                "id": "annotations",
                "match": {"name": "ExperimentAnnotations", "type": "Markers"},
                "channels": [{"index": 0}],
                "views": [view],
            }
        ]
    }


def test_progress_and_filter_fields_load_from_the_document(tmp_path) -> None:
    config = monitor_config_from_document(
        _document(
            {
                "type": "progress",
                "trial_total": 240,
                "block_total": 8,
                "trial_event": "word_trial",
                "trial_field": "n",
            }
        ),
        tmp_path / "x.monitor.json",
    )
    view = config.streams[0].views[0]
    assert (view.trial_total, view.block_total) == (240, 8)
    assert (view.trial_event, view.trial_field) == ("word_trial", "n")

    roll = (
        monitor_config_from_document(
            _document(
                {"type": "markers", "marker_events": ["speech_trial"], "marker_label": "{word}"}
            ),
            tmp_path / "x.monitor.json",
        )
        .streams[0]
        .views[0]
    )
    assert roll.marker_events == ("speech_trial",) and roll.marker_label == "{word}"


@pytest.mark.parametrize(
    "view",
    [
        {"type": "progress", "trial_total": 0},
        {"type": "markers", "marker_events": []},
        {"type": "markers", "marker_events": "speech_trial"},
    ],
)
def test_schema_rejects_invalid_progress_and_filter_fields(tmp_path, view: dict) -> None:
    with pytest.raises(ConfigError):
        monitor_config_from_document(_document(view), tmp_path / "x.monitor.json")
