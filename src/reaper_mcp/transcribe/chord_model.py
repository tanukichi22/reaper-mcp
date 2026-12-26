"""BTC CL でコード区間を出す。入力は元の曲。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np

from .chords import idx_to_voca, voca_label
from .models import btc_path

__all__ = ["detect_segments"]

_SR = 22050
_HOP = 2048
_N_BINS = 144
_BINS_PER_OCTAVE = 24
_FRAME_SEC = _HOP / _SR


def detect_segments(path: Path) -> tuple[list[dict[str, Any]], float]:
    import librosa
    import torch

    from .third_party.btc.model import BTCModel

    y, sr = librosa.load(str(path), sr=_SR, mono=True)
    cqt = librosa.cqt(
        y,
        sr=sr,
        n_bins=_N_BINS,
        bins_per_octave=_BINS_PER_OCTAVE,
        hop_length=_HOP,
        fmin=librosa.note_to_hz("C1"),
    )
    feat = np.log(np.abs(cqt) + 1e-6).T.astype(np.float32)

    ckpt = torch.load(btc_path(), map_location="cpu", weights_only=True)
    state = ckpt["model_state_dict"] if isinstance(ckpt, dict) and "model_state_dict" in ckpt else ckpt
    norm = ckpt.get("normalization") if isinstance(ckpt, dict) else None
    if isinstance(norm, dict):
        mean = float(np.asarray(norm.get("mean", -2.370)).reshape(-1)[0])
        std = float(np.asarray(norm.get("std", 1.963)).reshape(-1)[0])
    else:
        mean, std = -2.370, 1.963
    table = _idx_table(ckpt)

    feat = (feat - mean) / max(std, 1e-6)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    model = BTCModel()
    model.load_state_dict(state, strict=True)
    model.to(device)
    model.eval()
    with torch.no_grad():
        x = torch.from_numpy(feat).unsqueeze(0).to(device)
        pred, prob = model.predict(x)
    pred = pred.squeeze(0).cpu().numpy()
    prob = prob.squeeze(0).cpu().numpy()

    segments: list[dict[str, Any]] = []
    if pred.size == 0:
        return segments, 0.0
    start = 0
    for i in range(1, len(pred) + 1):
        if i < len(pred) and pred[i] == pred[start]:
            continue
        label = voca_label(int(pred[start]), table)
        segments.append(
            {
                "start": start * _FRAME_SEC,
                "end": i * _FRAME_SEC,
                "chord": label,
                "prob": float(prob[start:i].mean()),
            }
        )
        start = i
    mean_p = float(prob.mean()) if prob.size else 0.0
    return segments, mean_p


def _idx_table(ckpt: object) -> dict[int, str]:
    fallback = idx_to_voca()
    if not isinstance(ckpt, dict):
        return fallback
    raw = ckpt.get("idx_to_chord")
    if raw is None:
        return fallback
    if isinstance(raw, dict):
        return {int(k): str(v) for k, v in raw.items()}
    return {i: str(v) for i, v in enumerate(raw)}
