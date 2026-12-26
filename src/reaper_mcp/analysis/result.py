"""推定値（テンポ・キー）の返り値の形。音声の解析と採譜で同じにする。

```json
{"candidates": [{"key": "A minor", "score": 0.82}, {"key": "C major", "score": 0.71}],
 "confidence": "mid", "method": "chroma"}
```

- **必ず候補で返す。** 1 つに決め打ちすると、倍テンポや平行調の取り違えを LLM が断定口調で伝える
- ``method`` で推定のやり方を返す。解析と採譜で値が食い違ったとき、どちらの推定かを
  説明文ではなく返り値だけで分かるようにする

依存なし（numpy を import しない）。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal

__all__ = ["CONFIDENCE", "Confidence", "METHODS", "estimate", "confidence_level"]

Confidence = Literal["high", "mid", "low"]
CONFIDENCE: tuple[str, ...] = ("high", "mid", "low")

#: 推定のやり方。増やすときはここに足す（返り値に知らない method が出ないように）。
METHODS: frozenset[str] = frozenset(
    {
        "autocorr",       # 解析: spectral flux の自己相関（テンポ）
        "chroma",         # 解析: 音声のクロマ（キー）
        "midi",           # MIDI の音高を数えたもの（キー）
        "beat_this",      # 採譜: Beat This!（テンポ）
        "chords+chroma",  # 採譜: コード進行 ＋ クロマ（キー）
    }
)


def estimate(
    candidates: Sequence[dict[str, Any]],
    *,
    confidence: str,
    method: str,
    double_or_half: bool | None = None,
) -> dict[str, Any]:
    """推定値を共通の形にする。形を崩した呼び出しはここで止める。

    ``double_or_half`` はテンポだけに付ける（キーでは None のまま渡す）。
    """
    if not candidates:
        raise ValueError("推定値の候補が空です（推定できなかったなら結果ごと出さない）")
    if confidence not in CONFIDENCE:
        raise ValueError(f"confidence は {' / '.join(CONFIDENCE)} のどれかです: {confidence!r}")
    if method not in METHODS:
        raise ValueError(f"知らない method です: {method!r}（{', '.join(sorted(METHODS))}）")
    out: dict[str, Any] = {
        "candidates": [dict(c) for c in candidates],
        "confidence": confidence,
        "method": method,
    }
    if double_or_half is not None:
        out["double_or_half"] = double_or_half
    return out


def confidence_level(value: float, *, high: float, mid: float) -> str:
    """しきい値で 3 段に分ける。``value >= high`` なら high。"""
    if value >= high:
        return "high"
    if value >= mid:
        return "mid"
    return "low"
