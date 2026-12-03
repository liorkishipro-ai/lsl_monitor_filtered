import copy
import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from scipy import signal

from lsl_monitor.app import panel_snapshot
from lsl_monitor.config import (
    ChannelConfig,
    ConfigError,
    FilterConfig,
    StreamConfig,
    monitor_config_from_document,
)
from lsl_monitor.designer import new_document
from lsl_monitor.filters import StreamFilter, design_sos
from lsl_monitor.lsl import LSLStreamWorker
from lsl_monitor.model import StreamBuffer

EMG_FILTER = FilterConfig(notch_hz=(50.0, 100.0, 150.0, 200.0), bandpass_hz=(25.0, 249.0))
EMG_RATE = 500.0


def _gain_db(sos: np.ndarray, frequency: float, sample_rate: float) -> float:
    _, response = signal.sosfreqz(sos, worN=[frequency], fs=sample_rate)
    return float(20 * np.log10(abs(response[0])))


def test_emg_filter_removes_mains_harmonics_and_low_frequencies() -> None:
    sos = design_sos(EMG_FILTER, EMG_RATE)

    for mains in (50.0, 100.0, 150.0, 200.0):
        assert _gain_db(sos, mains, EMG_RATE) < -20.0, mains
    assert _gain_db(sos, 5.0, EMG_RATE) < -20.0
    assert _gain_db(sos, 80.0, EMG_RATE) == pytest.approx(0.0, abs=1.0)
    assert _gain_db(sos, 175.0, EMG_RATE) == pytest.approx(0.0, abs=1.0)


def test_filter_frequencies_must_be_below_nyquist() -> None:
    with pytest.raises(ConfigError, match="Nyquist"):
        design_sos(EMG_FILTER, 250.0)
    with pytest.raises(ConfigError, match="regular"):
        design_sos(EMG_FILTER, 0.0)


def test_chunked_filtering_matches_filtering_the_whole_signal() -> None:
    sos = design_sos(EMG_FILTER, EMG_RATE)
    rng = np.random.default_rng(0)
    data = rng.normal(size=(2000, 3)) + 500.0

    whole = StreamFilter(sos, 3).process(data)
    chunked_filter = StreamFilter(sos, 3)
    edges = [0, 1, 17, 300, 301, 1024, 2000]
    pieces = zip(edges, edges[1:], strict=False)
    chunked = np.vstack([chunked_filter.process(data[start:end]) for start, end in pieces])

    np.testing.assert_allclose(chunked, whole, rtol=1e-10, atol=1e-10)


def test_electrode_dc_offset_does_not_ring_at_startup() -> None:
    sos = design_sos(EMG_FILTER, EMG_RATE)

    output = StreamFilter(sos, 2).process(np.full((200, 2), 3000.0))

    assert np.max(np.abs(output)) < 1e-6


def test_missing_sample_stays_missing_without_poisoning_later_output() -> None:
    sos = design_sos(EMG_FILTER, EMG_RATE)
    rng = np.random.default_rng(1)
    data = rng.normal(size=(400, 2))
    data[100, 0] = np.nan

    output = StreamFilter(sos, 2).process(data)

    assert np.isnan(output[100, 0])
    assert np.isfinite(np.delete(output[:, 0], 100)).all()
    assert np.isfinite(output[:, 1]).all()


def test_missing_samples_at_chunk_start_hold_the_previous_chunk_value() -> None:
    sos = design_sos(EMG_FILTER, EMG_RATE)
    stream_filter = StreamFilter(sos, 1)
    stream_filter.process(np.ones((50, 1)))

    output = stream_filter.process(np.array([[np.nan], [np.nan], [1.0]]))

    assert np.isnan(output[:2, 0]).all()
    assert np.isfinite(output[2, 0])


def _document_with_filter() -> dict:
    document = new_document()
    stream = document["streams"][0]
    stream["filter"] = {"notch_hz": [50, 100], "bandpass_hz": [25, 249]}
    stream["views"] = [
        {"type": "traces"},
        {"type": "psd"},
        {"type": "spectrogram", "channels": [0]},
        {"type": "psd", "filtered": True},
        {"type": "traces", "filtered": False},
    ]
    return document


def test_filter_config_loads_and_spectral_panels_default_to_raw() -> None:
    config = monitor_config_from_document(_document_with_filter())
    stream = config.streams[0]

    assert stream.filter == FilterConfig(notch_hz=(50.0, 100.0), bandpass_hz=(25.0, 249.0))
    assert [view.shows_filtered for view in stream.views] == [True, False, False, True, False]


def test_filter_config_rejects_inverted_band_and_drops_an_empty_filter() -> None:
    inverted = _document_with_filter()
    inverted["streams"][0]["filter"]["bandpass_hz"] = [200, 25]
    empty = _document_with_filter()
    empty["streams"][0]["filter"] = {}

    with pytest.raises(ConfigError, match="upper edge"):
        monitor_config_from_document(inverted)
    assert monitor_config_from_document(empty).streams[0].filter is None


def test_buffer_keeps_raw_and_filtered_samples_aligned() -> None:
    buffer = StreamBuffer("emg", channel_count=1, max_points=10)
    buffer.reset_channels(["EMG"], [None], 500.0, max_points=10, filtered=True)
    buffer.append([[1.0], [2.0]], [1.0, 1.002], [[0.1], [0.2]])
    buffer.append([[3.0]], [1.004])

    snapshot = buffer.snapshot(now_lsl_time=1.01, inactive_after=2.0)

    assert snapshot.samples.tolist() == [[1.0, 2.0, 3.0]]
    assert snapshot.filtered_samples is not None
    np.testing.assert_array_equal(snapshot.filtered_samples, [[0.1, 0.2, np.nan]])
    assert panel_snapshot(snapshot, True).samples is snapshot.filtered_samples
    assert panel_snapshot(snapshot, False).samples is snapshot.samples


def test_buffer_without_filter_reports_no_filtered_samples() -> None:
    buffer = StreamBuffer("emg", channel_count=1, max_points=10)
    buffer.append([[1.0]], [1.0], [[0.5]])

    snapshot = buffer.snapshot(now_lsl_time=1.0, inactive_after=2.0)

    assert snapshot.filtered_samples is None
    assert panel_snapshot(snapshot, True) is snapshot


class _Info:
    def __init__(self, rate: float) -> None:
        self.rate = rate

    def name(self) -> str:
        return "XtrodesEMG"

    def type(self) -> str:
        return "EMG"

    def source_id(self) -> str:
        return "emg-1"

    def hostname(self) -> str:
        return "lab-pc"

    def channel_count(self) -> int:
        return 2

    def nominal_srate(self) -> float:
        return self.rate

    def desc(self):
        raise RuntimeError("no metadata")


class _Inlet:
    def __init__(self, info: _Info) -> None:
        self.stream_info = info
        self.pulls = 0

    def open_stream(self, timeout: float) -> None:
        pass

    def info(self, timeout: float) -> _Info:
        return self.stream_info

    def time_correction(self, timeout: float) -> float:
        return 0.0

    def pull_chunk(self, timeout: float, max_samples: int) -> tuple[list, list]:
        self.pulls += 1
        if self.pulls <= 3:
            start = (self.pulls - 1) * 100
            return [[1000.0, -1000.0]] * 100, [
                (start + step) / self.stream_info.rate for step in range(100)
            ]
        time.sleep(0.01)
        return [], []

    def close_stream(self) -> None:
        pass


class _Pylsl:
    def __init__(self, rate: float) -> None:
        self.stream_info = _Info(rate)

    def resolve_streams(self, wait_time: float) -> list[_Info]:
        return [self.stream_info]

    def StreamInlet(self, info: _Info, max_buflen: int, recover: bool) -> _Inlet:
        return _Inlet(info)

    def local_clock(self) -> float:
        return 0.5


def _run_worker(rate: float, stream_filter: FilterConfig):
    worker = LSLStreamWorker(
        StreamConfig(
            id="emg",
            match={"type": "EMG"},
            channels=(ChannelConfig(index=0), ChannelConfig(index=1)),
            views=(),
            filter=stream_filter,
        ),
        history_seconds=5.0,
        inactive_after=2.0,
        max_points=10000,
        pylsl_module=_Pylsl(rate),
    )
    worker.start()
    deadline = time.monotonic() + 2.0
    while worker.snapshot().timestamps.size < 300 and time.monotonic() < deadline:
        time.sleep(0.005)
    snapshot = worker.snapshot()
    worker.stop()
    return snapshot


def test_worker_filters_selected_channels_and_keeps_raw_samples() -> None:
    snapshot = _run_worker(EMG_RATE, EMG_FILTER)

    assert snapshot.timestamps.size == 300
    assert snapshot.samples[0].tolist() == [1000.0] * 300
    assert snapshot.filtered_samples is not None
    assert np.max(np.abs(snapshot.filtered_samples)) < 1e-3
    assert "filter: notch 50/100/150/200 Hz, band-pass 25-249 Hz" in snapshot.message


def test_worker_shows_raw_samples_when_the_filter_cannot_be_built() -> None:
    snapshot = _run_worker(250.0, EMG_FILTER)

    assert snapshot.timestamps.size == 300
    assert snapshot.filtered_samples is None
    assert "FILTER OFF" in snapshot.message and "Nyquist" in snapshot.message


def test_designer_edit_keeps_hand_set_filter_settings() -> None:
    from PySide6 import QtWidgets

    from lsl_monitor.designer import DesignerWindow

    application = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    document = _document_with_filter()
    window = DesignerWindow(copy.deepcopy(document))
    window.show()
    application.processEvents()

    window.view_list.setCurrentRow(3)
    application.processEvents()
    window.view_title_edit.setText("Filtered spectrum")
    window._view_changed()
    edited = window.document["streams"][0]

    assert edited["filter"] == document["streams"][0]["filter"]
    assert edited["views"][3]["filtered"] is True
    assert edited["views"][3]["title"] == "Filtered spectrum"
    window.close()
