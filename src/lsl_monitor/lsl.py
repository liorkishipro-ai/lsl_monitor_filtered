"""LSL discovery, connection, reconnection, and timestamp-aware buffering."""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable
from difflib import SequenceMatcher
from typing import Any

import numpy as np

from lsl_monitor.config import ConfigError, StreamConfig, resolve_channel_indices
from lsl_monitor.filters import StreamFilter, design_sos
from lsl_monitor.model import StreamBuffer, StreamSnapshot

logger = logging.getLogger(__name__)

# Opening an inlet and fetching its full description crosses the network for
# outlets on other lab PCs. One second is too short when every worker connects
# at once, and a timeout here used to count against the outlet.
OPEN_TIMEOUT_SECONDS = 5.0
# Backoff for an outlet that cannot be opened or never delivers data. An outlet
# that was streaming and then dropped is retried immediately instead.
MIN_RETRY_SECONDS = 0.5
MAX_RETRY_SECONDS = 5.0
# A regular-rate inlet silent for this long is treated as a dead connection.
# With `recover=False` liblsl runs no watchdog of its own, so a TCP link that
# stops without an error would otherwise leave the panel stuck forever.
MIN_STALL_SECONDS = 5.0


class StreamStalledError(RuntimeError):
    """A connected regular-rate inlet stopped delivering samples."""


def read_channel_labels(info: Any, channel_count: int) -> list[str]:
    """Read LSL channel labels with deterministic fallbacks."""

    labels: list[str] = []
    try:
        channel = info.desc().child("channels").child("channel")
        for index in range(channel_count):
            label = channel.child_value("label")
            labels.append(label or f"Ch{index}")
            channel = channel.next_sibling()
    except Exception:
        labels = []
    labels.extend(f"Ch{index}" for index in range(len(labels), channel_count))
    return labels


def is_marker_stream(info: Any, string_format: int = 3) -> bool:
    """Return whether a stream carries string markers instead of numbers.

    `string_format` is `pylsl.cf_string`. Streams whose info does not report a
    channel format are treated as numeric.
    """

    try:
        return int(info.channel_format()) == int(string_format)
    except Exception:
        return False


def stream_matches(info: Any, rules: dict[str, str]) -> bool:
    """Return whether StreamInfo matches every configured rule."""

    values = {
        "name": info.name(),
        "type": info.type(),
        "source_id": info.source_id(),
        "hostname": stream_hostname(info),
    }
    for key in ("name", "type", "source_id", "hostname"):
        if key in rules and values[key] != rules[key]:
            return False
    identity = rules.get("identity")
    if identity is not None and (
        values["name"] != identity or values["source_id"] != identity
    ):
        return False
    pattern = rules.get("name_regex")
    return pattern is None or re.search(pattern, values["name"]) is not None


def stream_hostname(info: Any) -> str:
    """Return an outlet hostname, tolerating incomplete legacy metadata."""

    try:
        return str(info.hostname())
    except Exception:
        return ""


def full_stream_name(info: Any) -> str:
    """Return the complete outlet identity shown in panel title rows."""

    name = str(info.name())
    hostname = stream_hostname(info)
    return f"{name} @ {hostname}" if hostname else name


def _normalized_identity(value: str) -> str:
    return "".join(character for character in value.casefold() if character.isalnum())


def _identity_similarity(expected: str, actual: str) -> float:
    expected_key = _normalized_identity(expected)
    actual_key = _normalized_identity(actual)
    if expected_key == actual_key:
        return 1.0
    if expected_key and actual_key.startswith(expected_key):
        return 0.95
    return SequenceMatcher(None, expected_key, actual_key).ratio()


def select_stream(streams: list[Any], rules: dict[str, str]) -> Any | None:
    """Select the closest outlet, requiring hostname disambiguation for a tie."""

    closest = closest_streams(streams, rules)
    if not closest:
        return None
    if len(closest) > 1:
        names = ", ".join(full_stream_name(info) for info in closest)
        raise ConfigError(
            f"Multiple equally close LSL streams match ({names}); "
            "choose one for this run"
        )
    return closest[0]


def closest_streams(streams: list[Any], rules: dict[str, str]) -> list[Any]:
    """Return all outlets tied for the best exact or suffix match."""

    exact = [info for info in streams if stream_matches(info, rules)]
    if exact:
        return exact

    candidates: list[tuple[float, Any]] = []
    for info in streams:
        if "type" in rules and info.type() != rules["type"]:
            continue
        if "hostname" in rules and stream_hostname(info) != rules["hostname"]:
            continue
        pattern = rules.get("name_regex")
        if pattern is not None and re.search(pattern, info.name()) is None:
            continue
        similarities = [
            _identity_similarity(rules[key], str(getattr(info, key)()))
            for key in ("name", "source_id")
            if key in rules
        ]
        if "identity" in rules:
            similarities.extend(
                _identity_similarity(rules["identity"], str(getattr(info, key)()))
                for key in ("name", "source_id")
            )
        if similarities and min(similarities) < 0.6:
            continue
        candidates.append((sum(similarities), info))

    if not candidates:
        return []
    candidates.sort(key=lambda item: item[0], reverse=True)
    best_score = candidates[0][0]
    return [info for score, info in candidates if abs(score - best_score) < 1e-9]


def _stream_uid(info: Any) -> str:
    try:
        uid = str(info.uid())
    except Exception:
        uid = ""
    if uid:
        return uid
    return "\x1f".join(
        (str(info.name()), str(info.type()), str(info.source_id()), stream_hostname(info))
    )


def _stream_identity(info: Any) -> tuple[str, str, str, str]:
    return (
        str(info.name()),
        str(info.type()),
        str(info.source_id()),
        stream_hostname(info),
    )


def _choice_label(info: Any) -> str:
    source_id = str(info.source_id())
    label = full_stream_name(info)
    if source_id:
        label += f" · source_id={source_id}"
    uid = _stream_uid(info)
    return f"{label} · uid={uid[:8]}" if uid else label


class LSLStreamWorker:
    """Background consumer for one configured LSL stream."""

    def __init__(
        self,
        config: StreamConfig,
        history_seconds: float,
        inactive_after: float,
        max_points: int,
        *,
        pylsl_module: Any | None = None,
        stall_after: float | None = None,
    ) -> None:
        self.config = config
        self.history_seconds = history_seconds
        self.inactive_after = inactive_after
        self.max_points = max_points
        self.stall_after = (
            stall_after
            if stall_after is not None
            else max(MIN_STALL_SECONDS, 3.0 * inactive_after)
        )
        self._nominal_srate = 0.0
        self._filter: StreamFilter | None = None
        self._last_status: tuple[bool, str] | None = None
        self._pylsl = pylsl_module
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._raw_indices: list[int] = []
        self._markers = False
        self.display_name = config.id
        self._selection_lock = threading.Lock()
        self._selection_candidates: dict[str, tuple[str, tuple[str, str, str, str]]] = {}
        self._preferred_uid: str | None = None
        self._preferred_identity: tuple[str, str, str, str] | None = None
        self._failed_streams: dict[str, tuple[int, float]] = {}
        self.buffer = StreamBuffer(config.id, len(config.channels), max_points)

    def _module(self) -> Any:
        if self._pylsl is None:
            import pylsl

            self._pylsl = pylsl
        return self._pylsl

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name=f"lsl-{self.config.id}", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)

    def snapshot(self) -> StreamSnapshot:
        now = float(self._module().local_clock())
        return self.buffer.snapshot(now, self.inactive_after)

    def selection_options(self) -> tuple[tuple[str, str], ...]:
        """Return runtime choices needed to disambiguate this configured stream."""

        with self._selection_lock:
            return tuple(
                (choice_id, label)
                for choice_id, (label, _) in self._selection_candidates.items()
            )

    def choose_stream(self, choice_id: str) -> None:
        """Attach this worker to a choice made in the runtime GUI."""

        with self._selection_lock:
            choice = self._selection_candidates.get(choice_id)
            if choice is None:
                return
            _, identity = choice
            self._preferred_uid = choice_id
            self._preferred_identity = identity
            self._selection_candidates = {}

    def _find_stream(self) -> Any | None:
        # liblsl documents that waits below 0.5 seconds may return only a
        # subset. A full second is important when several outlets start
        # together, as in the experiment demo.
        streams = self._module().resolve_streams(wait_time=1.0)
        retry_now = time.monotonic()
        streams = [
            info
            for info in streams
            if self._failed_streams.get(_stream_uid(info), (0, 0.0))[1] <= retry_now
        ]
        closest = closest_streams(streams, self.config.match)
        with self._selection_lock:
            preferred_uid = self._preferred_uid
            preferred_identity = self._preferred_identity
        for info in closest:
            if _stream_uid(info) == preferred_uid or _stream_identity(info) == preferred_identity:
                return info
        if len(closest) == 1:
            with self._selection_lock:
                self._selection_candidates = {}
            return closest[0]
        if len(closest) > 1:
            with self._selection_lock:
                self._selection_candidates = {
                    _stream_uid(info): (_choice_label(info), _stream_identity(info))
                    for info in closest
                }
            self.buffer.set_connection(False, "Choose which matching LSL stream to attach")
        return None

    def _set_status(self, connected: bool, message: str, level: int = logging.INFO) -> None:
        """Publish connection state and log each change once, not every poll."""

        self.buffer.set_connection(connected, message)
        if self._last_status != (connected, message):
            self._last_status = (connected, message)
            logger.log(level, "[%s] %s", self.config.id, message)

    def _record_failed_stream(self, info: Any) -> None:
        """Back off an outlet UID that cannot be opened or never sends data.

        A replacement outlet has a different UID and is tried immediately.
        """

        uid = _stream_uid(info)
        failures, _ = self._failed_streams.get(uid, (0, 0.0))
        failures += 1
        retry_delay = min(MAX_RETRY_SECONDS, MIN_RETRY_SECONDS * 2 ** (failures - 1))
        self._failed_streams[uid] = (failures, time.monotonic() + retry_delay)
        logger.info(
            "[%s] retrying %s in %.1f s (failure %d)",
            self.config.id,
            full_stream_name(info),
            retry_delay,
            failures,
        )

    def _record_stream_success(self, info: Any) -> None:
        self._failed_streams.pop(_stream_uid(info), None)

    def _connect(self, info: Any) -> Any:
        pylsl = self._module()
        inlet = pylsl.StreamInlet(
            info,
            max_buflen=max(1, int(self.history_seconds * 2)),
            recover=False,
        )
        try:
            inlet.open_stream(timeout=OPEN_TIMEOUT_SECONDS)
            # Resolver results contain only basic fields. Channel labels live in
            # the full description returned by an opened inlet.
            full_info = inlet.info(timeout=OPEN_TIMEOUT_SECONDS)
            channel_count = int(full_info.channel_count())
            metadata_labels = read_channel_labels(full_info, channel_count)
            indices, labels, colors = resolve_channel_indices(
                self.config.channels, metadata_labels, channel_count
            )
            nominal_srate = float(full_info.nominal_srate())
            expected_points = (
                int(max(1.0, nominal_srate) * self.history_seconds * 1.5)
                if nominal_srate > 0
                else self.max_points
            )
            capacity = min(self.max_points, max(512, expected_points))
            self._raw_indices = indices
            self._markers = is_marker_stream(
                full_info, int(getattr(pylsl, "cf_string", 3))
            )
            self._nominal_srate = nominal_srate
            self.display_name = full_stream_name(full_info)
            filter_problem = self._build_filter(nominal_srate, len(indices))
            self.buffer.reset_channels(
                labels,
                colors,
                nominal_srate,
                capacity,
                keep_data_if_unchanged=True,
                filtered=self._filter is not None,
            )
            if filter_problem:
                # Raw samples stay visible: a wrong filter must not blank the panel.
                self._set_status(
                    True,
                    f"Connected to {self.display_name} · FILTER OFF: {filter_problem}",
                    logging.WARNING,
                )
            elif self._filter is not None and self.config.filter is not None:
                self._set_status(
                    True,
                    f"Connected to {self.display_name} · filter: {self.config.filter.describe()}",
                )
            else:
                self._set_status(True, f"Connected to {self.display_name}")
            logger.info(
                "[%s] uid=%s source_id=%r %d ch @ %g Hz",
                self.config.id,
                _stream_uid(info),
                str(full_info.source_id()),
                channel_count,
                nominal_srate,
            )
            return inlet
        except Exception:
            try:
                inlet.close_stream()
            except Exception:
                pass
            raise

    def _build_filter(self, sample_rate: float, channel_count: int) -> str | None:
        """Prepare a fresh filter for a new connection; return why it is off, if so."""

        self._filter = None
        if self.config.filter is None:
            return None
        if self._markers:
            return "marker streams cannot be filtered"
        try:
            sos = design_sos(self.config.filter, sample_rate)
        except ConfigError as error:
            return str(error)
        self._filter = StreamFilter(sos, channel_count)
        return None

    def _run(self) -> None:
        inlet = None
        info = None
        correction = 0.0
        correction_due = 0.0
        # Monotonic time of the last delivered chunk (or of the connection), and
        # whether this connection has delivered anything at all.
        last_data = 0.0
        received = False
        while not self._stop.is_set():
            try:
                if inlet is None:
                    self._set_status(False, "Searching for matching LSL stream")
                    info = self._find_stream()
                    if info is None:
                        continue
                    inlet = self._connect(info)
                    correction_due = 0.0
                    last_data = time.monotonic()
                    received = False

                now = float(self._module().local_clock())
                if now >= correction_due:
                    try:
                        correction = float(inlet.time_correction(timeout=0.2))
                    except Exception:
                        # Clock synchronization can need longer than data startup,
                        # especially for several same-host inlets. Samples remain
                        # usable in the local clock domain while we retry.
                        correction_due = now + 1.0
                    else:
                        correction_due = now + 5.0
                chunk, timestamps = inlet.pull_chunk(timeout=0.1, max_samples=1024)
                if timestamps:
                    last_data = time.monotonic()
                    if not received:
                        received = True
                        self._record_stream_success(info)
                    corrected = [float(timestamp) + correction for timestamp in timestamps]
                    if self._markers:
                        entries = [
                            [str(sample[index]).strip() for index in self._raw_indices]
                            for sample in chunk
                        ]
                        self.buffer.append_markers(entries, corrected)
                    else:
                        selected = [
                            [sample[index] for index in self._raw_indices]
                            for sample in chunk
                        ]
                        filtered = None
                        if self._filter is not None:
                            filtered = self._filter.process(
                                np.asarray(selected, dtype=float)
                            ).tolist()
                        self.buffer.append(selected, corrected, filtered)
                elif (
                    self._nominal_srate > 0
                    and not self._markers
                    and time.monotonic() - last_data > self.stall_after
                ):
                    raise StreamStalledError(
                        f"no samples for {self.stall_after:.0f} s, reconnecting"
                    )
            except ConfigError as error:
                self._set_status(False, str(error), logging.ERROR)
                try:
                    if inlet is not None:
                        inlet.close_stream()
                except Exception:
                    pass
                self._stop.wait(1.0)
                inlet = None
            except Exception as error:
                self._set_status(
                    False,
                    f"Disconnected: {type(error).__name__}: {error}",
                    logging.WARNING,
                )
                # An outlet that was streaming is retried at once: a dropped
                # LAN link is the common case and the outlet is still alive.
                # Only outlets that never delivered on this connection back off.
                if info is not None and not received:
                    self._record_failed_stream(info)
                try:
                    if inlet is not None:
                        inlet.close_stream()
                except Exception:
                    pass
                inlet = None
                info = None
                received = False
                self._stop.wait(0.5)
        try:
            if inlet is not None:
                inlet.close_stream()
        except Exception:
            pass
        self._set_status(False, "Stopped")


class StreamManager:
    """Own and expose all configured stream workers."""

    def __init__(
        self,
        workers: list[LSLStreamWorker],
        clock: Callable[[], float],
    ) -> None:
        self.workers = workers
        self.clock = clock

    def start(self) -> None:
        for worker in self.workers:
            worker.start()

    def stop(self) -> None:
        for worker in self.workers:
            worker.stop()
