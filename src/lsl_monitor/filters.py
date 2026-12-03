"""Causal, stateful IIR filtering of live channels."""

from __future__ import annotations

import numpy as np
from scipy import signal

from lsl_monitor.config import ConfigError, FilterConfig


def design_sos(config: FilterConfig, sample_rate: float) -> np.ndarray:
    """Return one second-order-section cascade of every notch and the band-pass.

    Raises `ConfigError` when the stream has no regular rate or a frequency is
    not below the Nyquist frequency, since such a filter cannot be built.
    """

    if sample_rate <= 0:
        raise ConfigError("filtering needs a regular nominal sampling rate")
    nyquist = sample_rate / 2.0
    frequencies = list(config.notch_hz)
    if config.bandpass_hz is not None:
        frequencies.extend(config.bandpass_hz)
    too_high = [value for value in frequencies if value >= nyquist]
    if too_high:
        listed = ", ".join(f"{value:g}" for value in too_high)
        raise ConfigError(
            f"filter frequencies {listed} Hz are not below Nyquist "
            f"({nyquist:g} Hz at {sample_rate:g} Hz)"
        )

    sections: list[np.ndarray] = []
    for frequency in config.notch_hz:
        b, a = signal.iirnotch(frequency, config.notch_q, fs=sample_rate)
        sections.append(signal.tf2sos(b, a))
    if config.bandpass_hz is not None:
        sections.append(
            signal.butter(
                config.bandpass_order,
                list(config.bandpass_hz),
                btype="bandpass",
                fs=sample_rate,
                output="sos",
            )
        )
    return np.vstack(sections)


class StreamFilter:
    """Filter consecutive chunks of one stream as if they were one signal.

    The filter state carries over between chunks, so the output does not
    depend on how samples were split by the network. The state starts settled
    on the first sample, which avoids a large transient from an electrode DC
    offset. Non-finite input stays non-finite in the output, but the filter
    sees the channel's last finite value instead, so a single dropped sample
    cannot turn every later output into NaN.
    """

    def __init__(self, sos: np.ndarray, channel_count: int) -> None:
        self.sos = sos
        self.channel_count = channel_count
        self._state: np.ndarray | None = None
        self._last_finite = np.zeros(channel_count)

    def process(self, chunk: np.ndarray) -> np.ndarray:
        """Filter a `(samples, channels)` chunk and return the same shape."""

        values = np.array(chunk, dtype=float, copy=True)
        if values.ndim != 2 or values.shape[1] != self.channel_count or values.shape[0] == 0:
            return values
        missing = ~np.isfinite(values)
        if missing.any():
            self._hold_last_finite(values, missing)
        else:
            self._last_finite = values[-1].copy()
        if self._state is None:
            initial = signal.sosfilt_zi(self.sos)
            self._state = initial[:, :, np.newaxis] * values[0][np.newaxis, np.newaxis, :]
        output, self._state = signal.sosfilt(self.sos, values, axis=0, zi=self._state)
        output[missing] = np.nan
        return output

    def _hold_last_finite(self, values: np.ndarray, missing: np.ndarray) -> None:
        """Replace non-finite samples in place with each channel's previous finite one."""

        for channel in np.flatnonzero(missing.any(axis=0)):
            column = values[:, channel]
            gaps = missing[:, channel]
            # Index of the latest finite sample at or before each row, or -1.
            latest = np.where(~gaps, np.arange(column.size), -1)
            np.maximum.accumulate(latest, out=latest)
            previous = column[np.maximum(latest, 0)]
            values[:, channel] = np.where(latest >= 0, previous, self._last_finite[channel])
        self._last_finite = values[-1].copy()
