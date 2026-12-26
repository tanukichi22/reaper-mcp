"""拍の時刻 ↔ 参考曲の小節.拍.tick。

依存なし。Beat This! が出した拍と小節の頭を、reaper-mcp の位置・長さの書き方に揃える。
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from typing import Any

from ..core.units import TICKS_PER_BEAT, parse_duration, parse_position

__all__ = [
    "Bar",
    "Grid",
    "build_grid",
    "seconds_to_mbt",
    "mbt_to_seconds",
    "format_len",
    "parse_bars",
    "in_bars",
    "snap_choice",
]

_SIXTEENTH = TICKS_PER_BEAT / 4  # 240
_TRIPLET = TICKS_PER_BEAT / 3  # 320（8 分 3 連）


@dataclass(frozen=True)
class Bar:
    number: int
    start: float
    end: float
    beat_times: tuple[float, ...]
    pickup: bool = False

    @property
    def n_beats(self) -> int:
        return len(self.beat_times)

    @property
    def time_signature(self) -> str:
        return f"{self.n_beats}/4"


@dataclass(frozen=True)
class Grid:
    bars: tuple[Bar, ...]
    pickup: bool
    tempo_bpm: float
    tempo_stable: bool
    tempo_confidence: str
    time_signature: str
    duration: float

    @property
    def n_bars(self) -> int:
        return len(self.bars)


def _median_interval(beats: list[float]) -> float:
    gaps = [b - a for a, b in zip(beats, beats[1:]) if b > a]
    if not gaps:
        return 0.5
    return statistics.median(gaps)


def build_grid(
    beats: list[float] | tuple[float, ...],
    downbeats: list[float] | tuple[float, ...],
    duration: float,
) -> Grid:
    """拍と小節の頭から「n 小節目 = 時刻 a〜b」の対応表を作る。弱起は 1 小節目。"""
    beat_list = sorted(float(t) for t in beats if t >= 0)
    downs = sorted(float(t) for t in downbeats if t >= 0)
    if duration <= 0:
        raise ValueError("曲の長さが 0 です")
    if not beat_list:
        raise ValueError(
            "拍を検出できませんでした。別の参考曲を渡すか、テンポがはっきりした区間のファイルを渡してください"
        )

    interval = _median_interval(beat_list)
    pickup = bool(downs) and downs[0] > 0.5 * interval

    if not downs:
        # 小節の頭が取れなければ 4 拍で区切る
        downs = list(beat_list[::4])
        if downs[0] != beat_list[0]:
            downs.insert(0, beat_list[0])
        pickup = False

    boundaries = list(downs)
    if boundaries[-1] < duration:
        boundaries.append(duration)
    if boundaries[0] > 0 and not pickup:
        # 弱起なし。最初の小節の頭より前は捨て、1 小節目は最初の downbeat
        pass

    bars: list[Bar] = []
    if pickup:
        head = downs[0]
        pickup_beats = tuple(t for t in beat_list if t < head - 1e-6)
        if not pickup_beats:
            n = max(1, round(head / interval))
            pickup_beats = tuple(i * (head / n) for i in range(n))
        bars.append(Bar(1, 0.0, head, pickup_beats, pickup=True))
        starts = downs
    else:
        starts = downs

    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else duration
        if end <= start:
            continue
        times = tuple(t for t in beat_list if start - 1e-6 <= t < end - 1e-6)
        if not times:
            n = max(1, round((end - start) / interval))
            times = tuple(start + k * (end - start) / n for k in range(n))
        number = (i + 2) if pickup else (i + 1)
        bars.append(Bar(number, start, end, times, pickup=False))

    if not bars:
        raise ValueError("小節を組めませんでした")

    numbered = []
    for i, bar in enumerate(bars):
        numbered.append(
            Bar(i + 1, bar.start, bar.end, bar.beat_times, pickup=bar.pickup)
        )

    counts: dict[int, int] = {}
    for bar in numbered:
        if bar.pickup:
            continue
        counts[bar.n_beats] = counts.get(bar.n_beats, 0) + 1
    common = max(counts, key=counts.get) if counts else numbered[0].n_beats
    signature = f"{common}/4"

    gaps = [b - a for a, b in zip(beat_list, beat_list[1:]) if b > a]
    bpm = 60.0 / interval if interval > 0 else 120.0
    if gaps:
        mean = statistics.fmean(gaps)
        rel = (statistics.pstdev(gaps) / mean) if mean > 0 else 1.0
    else:
        rel = 1.0
    if rel < 0.04:
        confidence, stable = "high", True
    elif rel < 0.12:
        confidence, stable = "mid", True
    else:
        confidence, stable = "low", False

    return Grid(
        bars=tuple(numbered),
        pickup=pickup,
        tempo_bpm=round(bpm, 1),
        tempo_stable=stable,
        tempo_confidence=confidence,
        time_signature=signature,
        duration=float(duration),
    )


def _bar_at(grid: Grid, seconds: float) -> Bar:
    t = min(max(seconds, 0.0), grid.duration)
    for bar in grid.bars:
        if bar.start - 1e-9 <= t < bar.end - 1e-9:
            return bar
    return grid.bars[-1]


def seconds_to_mbt(seconds: float, grid: Grid) -> str:
    bar = _bar_at(grid, seconds)
    times = bar.beat_times
    ends = list(times[1:]) + [bar.end]
    beat_i = 0
    for i, (start, end) in enumerate(zip(times, ends, strict=True)):
        if seconds < end - 1e-12 or i == len(times) - 1:
            beat_i = i
            beat_start, beat_end = start, end
            break
    span = max(beat_end - beat_start, 1e-9)
    frac = (seconds - beat_start) / span
    ticks = int(round(frac * TICKS_PER_BEAT))
    beat = beat_i + 1
    if ticks >= TICKS_PER_BEAT:
        ticks = 0
        beat += 1
        if beat > bar.n_beats:
            nxt = bar.number + 1
            if nxt <= grid.n_bars:
                return f"{nxt}.1.0"
            beat = bar.n_beats
            ticks = TICKS_PER_BEAT - 1
    return f"{bar.number}.{beat}.{ticks}"


def mbt_to_seconds(mbt: str, grid: Grid) -> float:
    spec = parse_position(mbt)
    if spec["kind"] != "mbt":
        raise ValueError(f"小節.拍.tick で指定してください: {mbt!r}")
    number, beat, ticks = spec["bar"], spec["beat"], spec["ticks"]
    bar = next((b for b in grid.bars if b.number == number), None)
    if bar is None:
        raise ValueError(f"{number} 小節目はありません（1〜{grid.n_bars}）")
    idx = min(max(beat, 1), bar.n_beats) - 1
    start = bar.beat_times[idx]
    end = bar.beat_times[idx + 1] if idx + 1 < bar.n_beats else bar.end
    return start + (end - start) * (ticks / TICKS_PER_BEAT)


def format_len(beats: float, *, bar_beats: int | None = None) -> str:
    """拍数を reaper-mcp の長さの書き方にする。"""
    if beats <= 0:
        raise ValueError(f"長さは 0 より大きくしてください: {beats}")
    if bar_beats and math.isclose(beats, bar_beats, rel_tol=0, abs_tol=1e-3):
        return "1 bar"
    rounded = round(beats)
    if math.isclose(beats, rounded, rel_tol=0, abs_tol=1e-3) and rounded >= 1:
        return "1 beat" if rounded == 1 else f"{rounded} beats"
    candidates = (
        (4.0, "1/1"),
        (3.0, "1/2."),
        (2.0, "1/2"),
        (1.5, "1/4."),
        (1.0, "1/4"),
        (0.75, "1/8."),
        (2.0 / 3.0, "1/4t"),
        (0.5, "1/8"),
        (1.0 / 3.0, "1/8t"),
        (0.25, "1/16"),
        (1.0 / 6.0, "1/16t"),
        (0.125, "1/32"),
        (0.375, "1/16."),
    )
    best, name = min(candidates, key=lambda item: abs(item[0] - beats))
    if abs(best - beats) < 0.08:
        return name
    if beats >= 1:
        return f"{round(beats, 2)} beats"
    return name


def parse_bars(spec: str | None, n_bars: int) -> tuple[int, int]:
    """``"17-24"`` / ``"9"`` / None（全部）→ 閉区間（1 始まり、両端含む）。"""
    if spec is None or spec.strip() == "":
        return 1, n_bars
    text = spec.strip().replace(" ", "")
    if "-" in text:
        left, right = text.split("-", 1)
        start, end = int(left), int(right)
    else:
        start = end = int(text)
    if start < 1 or end < start:
        raise ValueError(
            f"小節の範囲を解釈できません: {spec!r}（例: \"17-24\"。1 始まり、両端を含む）"
        )
    if start > n_bars:
        raise ValueError(f"{start} 小節目はありません（1〜{n_bars}）")
    return start, min(end, n_bars)


def in_bars(mbt: str, start: int, end: int) -> bool:
    spec = parse_position(mbt)
    if spec["kind"] != "mbt":
        return False
    return start <= spec["bar"] <= end


def _tick_in_bar(seconds: float, bar: Bar) -> tuple[int, int]:
    times = bar.beat_times
    ends = list(times[1:]) + [bar.end]
    for i, (a, b) in enumerate(zip(times, ends, strict=True)):
        if seconds < b - 1e-12 or i == len(times) - 1:
            span = max(b - a, 1e-9)
            ticks = int(round((seconds - a) / span * TICKS_PER_BEAT))
            return i, min(max(ticks, 0), TICKS_PER_BEAT)
    return 0, 0


def _snap_one(seconds: float, grid: Grid, step: float) -> float:
    bar = _bar_at(grid, seconds)
    beat_i, ticks = _tick_in_bar(seconds, bar)
    snapped = round(ticks / step) * step
    beat = beat_i
    if snapped >= TICKS_PER_BEAT:
        snapped = 0
        beat += 1
    times = bar.beat_times
    if beat >= len(times):
        nxt = next((b for b in grid.bars if b.number == bar.number + 1), None)
        return nxt.start if nxt is not None else bar.end
    start = times[beat]
    end = times[beat + 1] if beat + 1 < len(times) else bar.end
    return start + (end - start) * (snapped / TICKS_PER_BEAT)


def snap_choice(times: list[float], grid: Grid) -> str:
    """16 分既定。3 連のほうが吸着誤差が明らかに小さいときだけ ``\"triplet\"``。"""
    if not times:
        return "16th"

    def err(step: float) -> float:
        return statistics.fmean(abs(_snap_one(t, grid, step) - t) for t in times)

    e16, etrip = err(_SIXTEENTH), err(_TRIPLET)
    if etrip < 0.5 * e16 and etrip < e16:
        return "triplet"
    return "16th"


def snap_time(seconds: float, grid: Grid, grid_kind: str) -> float:
    step = _TRIPLET if grid_kind == "triplet" else _SIXTEENTH
    return _snap_one(seconds, grid, step)


def beats_between(start: float, end: float, grid: Grid) -> float:
    """2 時刻のあいだの拍数（テンポが揺れても実測の拍で数える）。"""
    if end <= start:
        return 0.0
    total = 0.0
    t = start
    guard = 0
    while t < end - 1e-9 and guard < 10000:
        bar = _bar_at(grid, t)
        times = bar.beat_times
        ends = list(times[1:]) + [bar.end]
        progressed = False
        for a, b in zip(times, ends, strict=True):
            if b <= t + 1e-12:
                continue
            piece = min(b, end) - max(a, t)
            span = max(b - a, 1e-9)
            if piece > 0:
                total += piece / span
                t = min(b, end)
                progressed = True
                if t >= end - 1e-9:
                    return total
        if not progressed:
            t = bar.end
        guard += 1
    return total


def compact_start(prev_end: str | None, start: str) -> str | None:
    """直前の終端に続くなら start を省略する（write_midi と同じ規則）。"""
    if prev_end is None or prev_end != start:
        return start
    return None


def len_to_beats(spec: str, bar_beats: int | None = None) -> float:
    parsed = parse_duration(spec)
    kind = parsed["kind"]
    if kind == "bars":
        return float(parsed["value"]) * (bar_beats or 4)
    if kind == "beats":
        return float(parsed["value"])
    if kind == "note":
        # 4/4 で 1/4 = 1 拍。mult が付点・3 連
        return (4 * parsed["num"] / parsed["den"]) * parsed["mult"]
    raise ValueError(f"拍に直せない長さです: {spec!r}")


def add_mbt(start: str, length: str, grid: Grid) -> str:
    t0 = mbt_to_seconds(start, grid)
    bar = _bar_at(grid, t0)
    beats = len_to_beats(length, bar.n_beats)
    # 拍を進める
    t = t0
    remaining = beats
    guard = 0
    while remaining > 1e-9 and guard < 10000:
        bar = _bar_at(grid, t)
        times = bar.beat_times
        ends = list(times[1:]) + [bar.end]
        stepped = False
        for a, b in zip(times, ends, strict=True):
            if b <= t + 1e-12:
                continue
            span = max(b - a, 1e-9)
            used = (t - a) / span if t > a else 0.0
            left = 1.0 - used
            take = min(left, remaining)
            t = t + take * span
            remaining -= take
            stepped = True
            break
        if not stepped:
            t = min(bar.end, grid.duration)
            remaining = 0
        guard += 1
    return seconds_to_mbt(min(t, grid.duration), grid)


def grid_to_dict(grid: Grid) -> dict[str, Any]:
    return {
        "pickup": grid.pickup,
        "tempo_bpm": grid.tempo_bpm,
        "tempo_stable": grid.tempo_stable,
        "tempo_confidence": grid.tempo_confidence,
        "time_signature": grid.time_signature,
        "duration": grid.duration,
        "bars": [
            {
                "number": b.number,
                "start": b.start,
                "end": b.end,
                "beat_times": list(b.beat_times),
                "pickup": b.pickup,
            }
            for b in grid.bars
        ],
    }


def grid_from_dict(data: dict[str, Any]) -> Grid:
    bars = tuple(
        Bar(
            number=int(row["number"]),
            start=float(row["start"]),
            end=float(row["end"]),
            beat_times=tuple(row["beat_times"]),
            pickup=bool(row.get("pickup", False)),
        )
        for row in data["bars"]
    )
    return Grid(
        bars=bars,
        pickup=bool(data["pickup"]),
        tempo_bpm=float(data["tempo_bpm"]),
        tempo_stable=bool(data["tempo_stable"]),
        tempo_confidence=str(data["tempo_confidence"]),
        time_signature=str(data["time_signature"]),
        duration=float(data["duration"]),
    )
