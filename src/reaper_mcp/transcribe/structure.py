"""構成。セクション名は A / B / C だけ。numpy が要る。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

__all__ = ["label_sections"]

_KERNEL = 4  # 小節。checkerboard の片側


def label_sections(
    features: Sequence[Sequence[float]],
    *,
    vocals: Sequence[bool],
    energy: Sequence[float],
    chords: Sequence[str],
) -> list[dict[str, Any]]:
    """小節ごとの特徴から区切りを探し、似た区間に A / B / C を付ける。"""
    import numpy as np

    n = len(features)
    if n == 0:
        return []
    mat = np.asarray(features, dtype=float)
    if mat.ndim != 2:
        raise ValueError("features は小節 × 次元の 2 次元です")
    # 正規化して余弦類似度
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms = np.maximum(norms, 1e-9)
    unit = mat / norms
    sim = unit @ unit.T

    k = min(_KERNEL, max(1, n // 4))
    novelty = np.zeros(n)
    for i in range(n):
        a0, a1 = max(0, i - k), i
        b0, b1 = i, min(n, i + k)
        if a1 <= a0 or b1 <= b0:
            continue
        within = 0.5 * (
            float(sim[a0:a1, a0:a1].mean()) + float(sim[b0:b1, b0:b1].mean())
        )
        across = float(sim[a0:a1, b0:b1].mean())
        novelty[i] = within - across

    # 極大。端は区切りにしない。閾値は中央値 + 0.5σ
    thr = float(np.median(novelty) + 0.5 * (np.std(novelty) + 1e-9))
    bounds = [0]
    for i in range(1, n - 1):
        if novelty[i] >= novelty[i - 1] and novelty[i] > novelty[i + 1] and novelty[i] >= thr:
            if i - bounds[-1] >= 2:
                bounds.append(i)
    if bounds[-1] != n:
        bounds.append(n)

    # 区間の平均特徴でクラスタ（貪欲。既存ラベルとの余弦が 0.85 以上なら同じ）
    letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    centroids: list[np.ndarray] = []
    labels: list[str] = []
    sections: list[dict[str, Any]] = []
    for s, e in zip(bounds[:-1], bounds[1:], strict=True):
        vec = mat[s:e].mean(axis=0)
        vnorm = float(np.linalg.norm(vec)) or 1e-9
        vec_u = vec / vnorm
        found = None
        for idx, c in enumerate(centroids):
            c_u = c / (float(np.linalg.norm(c)) or 1e-9)
            if float(vec_u @ c_u) >= 0.85:
                found = idx
                break
        if found is None:
            found = len(centroids)
            centroids.append(vec)
            labels.append(letters[found] if found < len(letters) else f"Z{found}")
        else:
            centroids[found] = 0.5 * centroids[found] + 0.5 * vec
        voc = sum(1 for v in vocals[s:e] if v) >= (e - s) / 2
        mean_e = float(sum(energy[s:e]) / max(1, e - s))
        chord_run: list[str] = []
        for name in chords[s:e]:
            if not chord_run or chord_run[-1] != name:
                chord_run.append(name)
        sections.append(
            {
                "label": labels[found],
                "start_bar": s + 1,
                "end_bar": e,
                "energy_value": mean_e,
                "vocals": voc,
                "chords": chord_run,
            }
        )

    values = [sec["energy_value"] for sec in sections]
    if values:
        lo, hi = min(values), max(values)
        span = hi - lo
        for sec in sections:
            if span < 1e-9:
                band = "mid"
            else:
                rel = (sec["energy_value"] - lo) / span
                band = "low" if rel < 1 / 3 else ("high" if rel > 2 / 3 else "mid")
            sec["energy"] = band
            del sec["energy_value"]
            sec["bars"] = f"{sec.pop('start_bar')}-{sec.pop('end_bar')}"
    return sections
