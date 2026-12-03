import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PySide6 import QtWidgets

from lsl_monitor.app import MonitorWindow
from lsl_monitor.config import StreamConfig, load_config, monitor_config_from_document
from lsl_monitor.designer import new_document
from lsl_monitor.mock import make_mock_snapshot

ROOT = Path(__file__).resolve().parents[1]


class MockWorker:
    def __init__(self, config: StreamConfig) -> None:
        self.config = config
        self.display_name = f"{config.id} outlet @ test-pc"
        self.stopped = False

    def snapshot(self):
        return make_mock_snapshot(self.config, now_lsl_time=100.0, history_seconds=10.0)

    def stop(self) -> None:
        self.stopped = True


def test_monitor_window_uses_responsive_custom_panel_geometry() -> None:
    application = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    config = load_config(ROOT / "json" / "example.monitor.json")
    workers = [MockWorker(stream) for stream in config.streams]
    window = MonitorWindow(config, workers)
    window.resize(1200, 800)
    window.show()
    application.processEvents()
    window.refresh()
    assert window.panels[0][0].stream_label.text().endswith("@ test-pc")

    trace_geometry = window.panels[0][0].geometry()
    plane_geometry = window.panels[1][0].geometry()
    assert len(window.panels) == 6
    assert trace_geometry.width() > plane_geometry.width()
    assert trace_geometry.x() < plane_geometry.x()
    window.close()
    assert all(worker.stopped for worker in workers)


class FilteredWorker(MockWorker):
    """Serves a snapshot whose raw and filtered samples are told apart by value."""

    def snapshot(self):
        from dataclasses import replace

        base = super().snapshot()
        return replace(
            base,
            samples=np.zeros_like(base.samples),
            filtered_samples=np.ones_like(base.samples),
        )


def test_monitor_window_routes_filtered_samples_per_panel() -> None:
    application = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    document = new_document()
    stream = document["streams"][0]
    stream["filter"] = {"notch_hz": [50], "bandpass_hz": [25, 100]}
    stream["views"] = [{"type": "traces"}, {"type": "psd"}, {"type": "alive"}]
    config = monitor_config_from_document(document)
    worker = FilteredWorker(config.streams[0])
    window = MonitorWindow(config, [worker])
    received = []
    for panel, _ in window.panels:
        panel.update_snapshot = lambda snapshot, sink=received: sink.append(snapshot)
    window.show()
    application.processEvents()

    window.refresh()

    traces, psd, alive = (panel for panel, _ in window.panels)
    assert received[0].samples.max() == 1.0, "traces draw filtered samples"
    assert received[1].samples.max() == 0.0, "psd stays raw"
    assert traces.stream_label.text().endswith("@ test-pc · filtered")
    assert psd.stream_label.text().endswith("@ test-pc · raw")
    assert alive.stream_label.text().endswith("@ test-pc")
    window.close()
