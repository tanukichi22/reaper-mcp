"""テンポの倍・半分の組。

立ち上がりの周期からは「倍・半分のどちらか」までしか決まらない。比較実験では、
ゆっくりの曲（60 / 66 / 70）は重み付けをしても 3 曲とも 1 位が倍になった。
だから **2 つを遅い順に、score を付けずに返し**、``double_or_half: true`` を添える。
どちらを採るかは、依頼の文脈を持っている LLM か人間が決める。

依存なし（numpy を import しない）。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from .result import estimate

__all__ = ["PAIR_LOW", "MATCH_TOLERANCE", "double_or_half_pair", "tempo_estimate", "tempos_match"]

#: 組の遅いほうをこの範囲 [PAIR_LOW, 2·PAIR_LOW) に置く。
#: 推定は 60〜200 BPM で探すので、1 位が 120 以上なら半分と、120 未満なら倍と組む。
PAIR_LOW = 60.0

#: 一致とみなす差。
MATCH_TOLERANCE = 0.03


def double_or_half_pair(bpm: float) -> tuple[float, float]:
    """1 位のテンポ → (遅いほう, 速いほう)。速いほうは遅いほうのちょうど 2 倍。"""
    if not bpm > 0:
        raise ValueError(f"テンポは正の数です: {bpm!r}")
    slow = float(bpm)
    while slow >= 2 * PAIR_LOW:
        slow /= 2
    while slow < PAIR_LOW:
        slow *= 2
    return slow, slow * 2


def tempo_estimate(bpm: float, *, confidence: str, method: str = "autocorr") -> dict[str, Any]:
    slow, fast = double_or_half_pair(bpm)
    return estimate(
        [{"bpm": round(slow, 1)}, {"bpm": round(fast, 1)}],
        confidence=confidence,
        method=method,
        double_or_half=True,
    )


def _bpms(value: dict[str, Any] | Sequence[float]) -> list[float]:
    if isinstance(value, dict):
        return [float(c["bpm"]) for c in value.get("candidates", [])]
    return [float(v) for v in value]


def tempos_match(
    a: dict[str, Any] | Sequence[float],
    b: dict[str, Any] | Sequence[float],
    tolerance: float = MATCH_TOLERANCE,
) -> bool:
    """両方の候補のどれかが ``tolerance`` 以内で重なれば一致。

    片方が 70 / 140、もう片方が 140 / 280 でも一致とみなす。
    """
    for x in _bpms(a):
        for y in _bpms(b):
            if x > 0 and y > 0 and abs(x - y) <= tolerance * max(x, y):
                return True
    return False
