"""音高曲線 → 音符。numpy も torch も使わない。"""

from __future__ import annotations

import math
import statistics
from collections.abc import Sequence
from typing import Any

from ..core.units import note_name
from .timegrid import (
    Grid,
    add_mbt,
    beats_between,
    compact_start,
    format_len,
    seconds_to_mbt,
    snap_choice,
    snap_time,
)

__all__ = [
    "CONF_THRESHOLD",
    "HOLD_SECONDS",
    "ONSET_DB",
    "midi_from_hz",
    "curve_to_notes",
    "compact_notes",
]

#: RMVPE / RVC と同じ。これ未満のフレームは無声。
CONF_THRESHOLD = 0.03
#: 半音以上の変化がこれだけ続いたら区切る。しゃくりで切れすぎないように（実曲で調整）。
HOLD_SECONDS = 0.04
#: 同じ高さの連打を分ける音量の立ち上がり。
ONSET_DB = 6.0
A4_HZ = 440.0


def midi_from_hz(hz: float) -> float:
    if hz <= 0:
        return float("nan")
    return 69.0 + 12.0 * math.log2(hz / A4_HZ)


def _median(values: Sequence[float]) -> float:
    clean = [v for v in values if v == v]
    if not clean:
        return float("nan")
    return statistics.median(clean)


def _median_filter(values: list[float], radius: int = 2) -> list[float]:
    out: list[float] = []
    n = len(values)
    for i in range(n):
        window = values[max(0, i - radius) : min(n, i + radius + 1)]
        out.append(_median(window))
    return out


def _tuning_offset(midis: Sequence[float]) -> float:
    """A=440 からのずれ（セント）。有声フレームの小数 MIDI の中央値。"""
    fracs = []
    for m in midis:
        if m != m:
            continue
        delta = m - round(m)
        fracs.append(delta * 100.0)
    if len(fracs) < 8:
        return 0.0
    return statistics.median(fracs)


def curve_to_notes(
    times: Sequence[float],
    hz: Sequence[float],
    conf: Sequence[float],
    rms: Sequence[float],
    grid: Grid,
    *,
    conf_min: float = CONF_THRESHOLD,
) -> list[dict[str, Any]]:
    """フレーム列を ``{"note","start","len"}`` にする。格子は 16 分既定。"""
    n = min(len(times), len(hz), len(conf), len(rms))
    if n == 0:
        return []
    midis = [midi_from_hz(h) if c >= conf_min and h > 0 else float("nan") for h, c in zip(hz, conf)]
    offset_cents = _tuning_offset(midis)
    shifted = [m - offset_cents / 100.0 if m == m else m for m in midis]
    smoothed = _median_filter(shifted)

    hop = (times[1] - times[0]) if n > 1 else 0.01
    hold_frames = max(1, int(round(HOLD_SECONDS / hop)))

    voiced = [m == m and r > 1e-6 for m, r in zip(smoothed, rms)]
    segments: list[tuple[int, int]] = []
    i = 0
    while i < n:
        if not voiced[i]:
            i += 1
            continue
        j = i + 1
        pitch0 = smoothed[i]
        while j < n and voiced[j]:
            change = abs(smoothed[j] - pitch0) >= 1.0
            if change:
                ahead = smoothed[j : j + hold_frames]
                if ahead and all(abs(v - pitch0) >= 1.0 for v in ahead if v == v):
                    break
            if j > i:
                prev, cur = rms[j - 1], rms[j]
                if prev > 1e-8 and cur > prev:
                    db = 20.0 * math.log10(cur / prev)
                    if db >= ONSET_DB and abs(smoothed[j] - pitch0) < 0.5:
                        break
            j += 1
        segments.append((i, j))
        i = j

    raw: list[tuple[float, float, int]] = []
    for a, b in segments:
        if b <= a:
            continue
        pitch = _median(smoothed[a:b])
        if pitch != pitch:
            continue
        midi = int(round(pitch))
        midi = max(0, min(127, midi))
        t0, t1 = float(times[a]), float(times[b - 1]) + hop
        if t1 - t0 < hop * 0.5:
            continue
        raw.append((t0, t1, midi))

    if not raw:
        return []

    kind = snap_choice([t for t0, t1, _ in raw for t in (t0, t1)], grid)
    notes: list[dict[str, Any]] = []
    for t0, t1, midi in raw:
        s = snap_time(t0, grid, kind)
        e = snap_time(t1, grid, kind)
        if e <= s:
            e = snap_time(t1 + hop, grid, kind)
        if e <= s:
            continue
        start = seconds_to_mbt(s, grid)
        beats = beats_between(s, e, grid)
        if beats <= 0:
            continue
        notes.append(
            {
                "note": note_name(midi),
                "start": start,
                "len": format_len(beats),
            }
        )
    return notes


def compact_notes(notes: list[dict[str, Any]], grid: Grid) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    prev_end: str | None = None
    for item in notes:
        start = compact_start(prev_end, item["start"])
        row: dict[str, Any] = {"note": item["note"], "len": item["len"]}
        if start is not None:
            row["start"] = start
        out.append(row)
        prev_end = add_mbt(item["start"], item["len"], grid)
    return out
