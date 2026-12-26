"""12 半音の重み → 24 キーの候補（Krumhansl–Kessler）。キー名の表記もここで決める。

入力は **12 半音の重み**（C から順）。音声のクロマでも、MIDI の音高を数えたものでも、
採譜したコード進行を拍数で重み付けしたものでも、同じ関数に通せる。

取り違えやすいのは **平行調（C major と A minor）・5 度（C と G）・同主調（A minor と A major）**。
試作で 2 位に出たのは 5 度と同主調だった。だから必ず候補で返す。

依存なし（numpy を import しない）。
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from typing import Any

from .result import confidence_level, estimate

__all__ = [
    "PITCH_CLASSES",
    "MAJOR_PROFILE",
    "MINOR_PROFILE",
    "key_name",
    "parse_key",
    "key_scores",
    "estimate_key",
    "key_relation",
]

#: 音名（C = 0）。表示の既定。キー名はモードごとに下の表で決める。
PITCH_CLASSES = ("C", "Db", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B")

# 調号の少ない書き方に寄せる（Db major / C# minor）。6 個で並ぶ F# / Gb、D# / Eb は
# 楽譜でよく見る側（F# major / Eb minor）にした。比べるときは名前ではなく音高で比べる。
_MAJOR_NAMES = ("C", "Db", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B")
_MINOR_NAMES = ("C", "C#", "D", "Eb", "E", "F", "F#", "G", "G#", "A", "Bb", "B")

#: Krumhansl & Kessler (1982) の調性プロファイル。index 0 が主音。
MAJOR_PROFILE = (6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88)
MINOR_PROFILE = (6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17)

_MODES = ("major", "minor")

_LETTER = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
_KEY_RE = re.compile(r"^\s*([A-Ga-g])\s*([#b♯♭]*)\s*(major|minor|maj|min|m)?\s*$", re.IGNORECASE)

#: confidence の目安（上位 2 候補の差から出す）。**合成信号からの暫定値。**
#: 三和音の進行で 1 位 0.90〜0.94・差 0.14〜0.18、ピンクノイズで 1 位 0.49、
#: 音程のあるキックとスネアだけのドラムで 1 位 0.71・差 0.18 だった。
#: 差だけで決めるとドラムに high が付くので、1 位の相関の高さも見る。
KEY_HIGH_MARGIN = 0.12
KEY_MID_MARGIN = 0.05
#: high には 1 位の相関がこれ以上要る。
KEY_HIGH_SCORE = 0.8
#: 1 位の相関がこれ未満なら、差があっても low（プロファイルにそもそも似ていない）。
KEY_MIN_SCORE = 0.6


def key_name(tonic: int, mode: str) -> str:
    """(主音, モード) → ``"A minor"`` / ``"Ab major"``。"""
    if mode not in _MODES:
        raise ValueError(f"mode は major / minor です: {mode!r}")
    names = _MAJOR_NAMES if mode == "major" else _MINOR_NAMES
    return f"{names[tonic % 12]} {mode}"


def parse_key(name: str) -> tuple[int, str]:
    """``"A minor"`` / ``"F# major"`` / ``"Gb major"`` / ``"Am"`` → (主音, モード)。"""
    if not isinstance(name, str):
        raise TypeError(f"キー名は文字列で指定してください: {name!r}")
    m = _KEY_RE.match(name.replace("♯", "#").replace("♭", "b"))
    if not m:
        raise ValueError(f"キー名を解釈できません: {name!r}（例: \"A minor\" / \"Ab major\"）")
    letter, accidentals, mode = m.groups()
    tonic = _LETTER[letter.upper()] + accidentals.count("#") - accidentals.count("b")
    word = (mode or "major").lower()
    # "m" だけは小文字でも大文字でも minor（"Am"）。"M" を major とみなす流儀は採らない
    return tonic % 12, ("minor" if word in ("minor", "min", "m") else "major")


def _pearson(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    dx = [x - mx for x in xs]
    dy = [y - my for y in ys]
    sx = math.sqrt(sum(d * d for d in dx))
    sy = math.sqrt(sum(d * d for d in dy))
    if sx == 0.0 or sy == 0.0:
        return None
    return sum(a * b for a, b in zip(dx, dy, strict=True)) / (sx * sy)


def key_scores(weights: Sequence[float]) -> list[tuple[str, int, float]]:
    """24 キーの相関を高い順に返す。重みが平ら（無音・ノイズだけ）なら空。

    返り値は (キー名, 主音, 相関) ではなく ``(mode, tonic, score)``。名前は ``key_name`` で作る。
    """
    values = [float(w) for w in weights]
    if len(values) != 12:
        raise ValueError(f"12 半音の重みを渡してください（{len(values)} 個）")
    if any(math.isnan(v) or v < 0 for v in values):
        raise ValueError("重みは 0 以上の数です")

    out: list[tuple[str, int, float]] = []
    for mode, profile in (("major", MAJOR_PROFILE), ("minor", MINOR_PROFILE)):
        for tonic in range(12):
            rotated = [profile[(pc - tonic) % 12] for pc in range(12)]
            r = _pearson(values, rotated)
            if r is None:
                return []
            out.append((mode, tonic, r))
    out.sort(key=lambda row: row[2], reverse=True)
    return out


def estimate_key(
    weights: Sequence[float], *, method: str = "chroma", top: int = 3
) -> dict[str, Any] | None:
    """12 半音の重みからキーを推定する。推定できない（重みが平ら）なら None。"""
    scores = key_scores(weights)
    if not scores:
        return None
    best, second = scores[0][2], scores[1][2]
    if best < KEY_MIN_SCORE:
        confidence = "low"
    else:
        confidence = confidence_level(best - second, high=KEY_HIGH_MARGIN, mid=KEY_MID_MARGIN)
        if confidence == "high" and best < KEY_HIGH_SCORE:
            confidence = "mid"
    candidates = [
        {"key": key_name(tonic, mode), "score": round(score, 2)}
        for mode, tonic, score in scores[:top]
    ]
    return estimate(candidates, confidence=confidence, method=method)


def key_relation(a: str, b: str) -> str:
    """2 つのキーの関係。``"same"`` / ``"relative"``（平行調）/ ``"parallel"``（同主調）/ ``"different"``。

    取り違えやすい関係を差として出す。表記ゆれ（F# / Gb）は音高で吸収する。
    """
    ta, ma = parse_key(a)
    tb, mb = parse_key(b)
    if (ta, ma) == (tb, mb):
        return "same"
    if ta == tb:
        return "parallel"
    if ma != mb:
        major_tonic, minor_tonic = (ta, tb) if ma == "major" else (tb, ta)
        if (minor_tonic + 3) % 12 == major_tonic:
            return "relative"
    return "different"
