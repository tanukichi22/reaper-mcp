"""コード表記と拍への割り当て。torch は import しない。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from ..analysis.key import PITCH_CLASSES, estimate_key, parse_key
from .timegrid import (
    Grid,
    add_mbt,
    compact_start,
    format_len,
    seconds_to_mbt,
)

__all__ = [
    "QUALITY_TO_SUFFIX",
    "voca_label",
    "format_chord",
    "idx_to_voca",
    "assign_to_beats",
    "group_bar_chords",
    "apply_slash",
    "chord_weights",
    "estimate_from_chords",
    "summary_chords",
]

# BTC の品質 → リードシートの略記。
QUALITY_TO_SUFFIX = {
    "": "",
    "maj": "",
    "min": "m",
    "dim": "dim",
    "aug": "aug",
    "min6": "m6",
    "maj6": "6",
    "min7": "m7",
    "minmaj7": "mMaj7",
    "maj7": "maj7",
    "7": "7",
    "dim7": "dim7",
    "hdim7": "m7b5",
    "sus2": "sus2",
    "sus4": "sus4",
}

_BTC_ROOTS = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
_BTC_QUALITIES = (
    "min",
    "maj",
    "dim",
    "aug",
    "min6",
    "maj6",
    "min7",
    "minmaj7",
    "maj7",
    "7",
    "dim7",
    "hdim7",
    "sus2",
    "sus4",
)

_SHARP_TO_FLAT = {
    "C#": "Db",
    "D#": "Eb",
    "F#": "F#",
    "G#": "Ab",
    "A#": "Bb",
}

# 品質ごとの構成音（根音からの半音）。キー推定の 12 半音重みに使う。
_QUALITY_PCS = {
    "": (0, 4, 7),
    "maj": (0, 4, 7),
    "min": (0, 3, 7),
    "dim": (0, 3, 6),
    "aug": (0, 4, 8),
    "min6": (0, 3, 7, 9),
    "maj6": (0, 4, 7, 9),
    "min7": (0, 3, 7, 10),
    "minmaj7": (0, 3, 7, 11),
    "maj7": (0, 4, 7, 11),
    "7": (0, 4, 7, 10),
    "dim7": (0, 3, 6, 9),
    "hdim7": (0, 3, 6, 10),
    "sus2": (0, 2, 7),
    "sus4": (0, 5, 7),
}


def idx_to_voca() -> dict[int, str]:
    """BTC 170 クラス。品質が maj のときは根音だけ（元実装 ``idx2voca_chord``）。"""
    out: dict[int, str] = {}
    for i in range(168):
        root = _BTC_ROOTS[i // 14]
        quality = _BTC_QUALITIES[i % 14]
        out[i] = root if quality == "maj" else f"{root}:{quality}"
    out[168] = "X"
    out[169] = "N"
    return out


def _spell_root(token: str) -> str:
    token = token.strip()
    if token in PITCH_CLASSES:
        return token
    if token in _SHARP_TO_FLAT:
        return _SHARP_TO_FLAT[token]
    # Cb / E# など
    try:
        tonic, _ = parse_key(token + " major")
        return PITCH_CLASSES[tonic]
    except (ValueError, TypeError):
        return token


def format_chord(label: str, *, bass_pc: int | None = None) -> str:
    """``A:min7`` → ``Am7``。分数コードは ``G/B``（ベースにオクターブは付けない）。"""
    text = label.strip()
    if text in ("N", "X", "n", "x"):
        return text.upper()
    bass = None
    if "/" in text:
        text, bass_raw = text.split("/", 1)
        bass = _spell_root(bass_raw)
    if ":" in text:
        root_raw, quality = text.split(":", 1)
    else:
        root_raw, quality = text, ""
    root = _spell_root(root_raw)
    suffix = QUALITY_TO_SUFFIX.get(quality, quality)
    named = f"{root}{suffix}"
    if bass_pc is not None:
        root_pc = PITCH_CLASSES.index(root) if root in PITCH_CLASSES else None
        if root_pc is not None and bass_pc % 12 != root_pc:
            named = f"{named}/{PITCH_CLASSES[bass_pc % 12]}"
    elif bass:
        named = f"{named}/{bass}"
    return named


def voca_label(index: int, table: dict[int, str] | None = None) -> str:
    table = table or idx_to_voca()
    return table.get(int(index), "X")


def assign_to_beats(
    segments: Sequence[dict[str, Any]],
    grid: Grid,
) -> list[dict[str, Any]]:
    """拍ごとに、最も長く重なるコードを割り当てる。"""
    assigned: list[dict[str, Any]] = []
    for bar in grid.bars:
        times = bar.beat_times
        ends = list(times[1:]) + [bar.end]
        for beat_i, (a, b) in enumerate(zip(times, ends, strict=True)):
            best, best_overlap, best_p = "N", 0.0, 0.0
            for seg in segments:
                overlap = min(b, float(seg["end"])) - max(a, float(seg["start"]))
                if overlap > best_overlap:
                    best_overlap = overlap
                    best = str(seg["chord"])
                    best_p = float(seg.get("prob", 0.0))
            assigned.append(
                {
                    "bar": bar.number,
                    "beat": beat_i + 1,
                    "start": a,
                    "end": b,
                    "chord": best,
                    "prob": best_p,
                }
            )
    return assigned


def group_bar_chords(
    assigned: Sequence[dict[str, Any]],
    grid: Grid,
    *,
    bass_pc_at: dict[tuple[int, int], int] | None = None,
) -> list[dict[str, Any]]:
    """同じコードが続く拍をまとめ、``start`` / ``len`` を付ける。"""
    out: list[dict[str, Any]] = []
    i = 0
    while i < len(assigned):
        cur = assigned[i]
        j = i + 1
        while (
            j < len(assigned)
            and assigned[j]["chord"] == cur["chord"]
            and assigned[j]["bar"] == cur["bar"]
        ):
            j += 1
        bar = next(b for b in grid.bars if b.number == cur["bar"])
        start = seconds_to_mbt(cur["start"], grid)
        n_beats = j - i
        length = format_len(float(n_beats), bar_beats=bar.n_beats if cur["beat"] == 1 else None)
        bass_pc = None
        if bass_pc_at:
            bass_pc = bass_pc_at.get((cur["bar"], cur["beat"]))
        chord = format_chord(cur["chord"], bass_pc=bass_pc)
        item = {"chord": chord, "start": start, "len": length, "bar": cur["bar"]}
        out.append(item)
        i = j
    return out


def apply_slash(
    grouped: list[dict[str, Any]],
    bass_notes: Sequence[dict[str, Any]],
    grid: Grid,
) -> list[dict[str, Any]]:
    """ベースの最低音が根音と違えば分数コードにする。"""
    from ..core.units import parse_note

    if not bass_notes:
        return grouped
    out = []
    for item in grouped:
        start_t = _mbt_seconds(item["start"], grid)
        end_t = _mbt_seconds(add_mbt(item["start"], item["len"], grid), grid)
        pitches = [
            parse_note(n["note"])
            for n in bass_notes
            if start_t - 1e-6 <= _note_start(n, grid) < end_t - 1e-6
        ]
        bass_pc = min(pitches) % 12 if pitches else None
        chord = item["chord"]
        if bass_pc is not None and "/" not in chord:
            chord = format_chord(_unformat_for_slash(chord), bass_pc=bass_pc)
        out.append({**item, "chord": chord})
    return out


def _unformat_for_slash(named: str) -> str:
    """``Am7`` を BTC 風に戻さず、format_chord が根音を読める形にする。"""
    if named in ("N", "X"):
        return named
    # 既に略記。根音は先頭の音名
    if named[1:2] in ("#", "b"):
        root, rest = named[:2], named[2:]
    else:
        root, rest = named[:1], named[1:]
    inv = {v: k for k, v in QUALITY_TO_SUFFIX.items() if v}
    quality = inv.get(rest, "maj" if rest == "" else rest)
    if quality == "maj":
        return root
    return f"{root}:{quality}"


def _note_start(note: dict[str, Any], grid: Grid) -> float:
    start = note.get("start")
    if not start:
        return 0.0
    return _mbt_seconds(start, grid)


def _mbt_seconds(mbt: str, grid: Grid) -> float:
    from .timegrid import mbt_to_seconds

    return mbt_to_seconds(mbt, grid)


def summary_chords(grouped: Sequence[dict[str, Any]], bar_number: int) -> str:
    names = [c["chord"] for c in grouped if c["bar"] == bar_number]
    # 同じコードが 1 小節なら 1 語。複数なら "F G"
    uniq: list[str] = []
    for name in names:
        if not uniq or uniq[-1] != name:
            uniq.append(name)
    return " ".join(uniq) if uniq else "N"


def chord_weights(assigned: Sequence[dict[str, Any]]) -> list[float]:
    """拍数で重み付けした 12 半音。"""
    weights = [0.0] * 12
    table = idx_to_voca()
    for row in assigned:
        label = row["chord"]
        if label in table.values() and label in ("N", "X"):
            continue
        if label in ("N", "X"):
            continue
        text = label
        if "/" in text:
            text = text.split("/", 1)[0]
        if ":" in text:
            root_raw, quality = text.split(":", 1)
        elif text in _BTC_ROOTS or text in PITCH_CLASSES:
            root_raw, quality = text, "maj"
        else:
            continue
        try:
            tonic, _ = parse_key(_spell_root(root_raw) + " major")
        except (ValueError, TypeError):
            continue
        for i, pc in enumerate(_QUALITY_PCS.get(quality, (0, 4, 7))):
            weights[(tonic + pc) % 12] += (1.0 if i == 0 else 0.6)
    return weights


def estimate_from_chords(
    assigned: Sequence[dict[str, Any]],
    chroma: Sequence[float] | None = None,
) -> dict[str, Any] | None:
    weights = chord_weights(assigned)
    if chroma is not None and len(chroma) == 12:
        csum = sum(chroma)
        wsum = sum(weights)
        if csum > 0 and wsum > 0:
            scale = wsum / csum
            weights = [w + float(c) * scale for w, c in zip(weights, chroma, strict=True)]
        elif csum > 0:
            weights = [float(c) for c in chroma]
    if sum(weights) <= 0:
        return None
    return estimate_key(weights, method="chords+chroma")


def compact_chord_starts(items: list[dict[str, Any]], grid: Grid) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    prev_end: str | None = None
    for item in items:
        start = compact_start(prev_end, item["start"])
        row = {"chord": item["chord"], "len": item["len"]}
        if start is not None:
            row["start"] = start
        out.append(row)
        prev_end = add_mbt(item["start"], item["len"], grid)
    return out
