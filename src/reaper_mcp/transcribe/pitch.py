"""メロディ（RMVPE）とベース（pYIN）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np

from .models import rmvpe_path
from .notes import CONF_THRESHOLD, curve_to_notes
from .timegrid import Grid

__all__ = ["melody_notes", "bass_notes"]

_RMVPE_SR = 16000
_RMVPE_HOP = 160


def _load_mono(path: Path, sr: int) -> np.ndarray:
    import librosa

    y, _ = librosa.load(str(path), sr=sr, mono=True)
    return np.asarray(y, dtype=np.float32)


def _rms_frames(y: np.ndarray, hop: int, win: int) -> np.ndarray:
    if y.size == 0:
        return np.zeros(0, dtype=np.float32)
    pad = np.pad(y, (win // 2, win // 2))
    n = 1 + (pad.size - win) // hop
    if n <= 0:
        return np.array([float(np.sqrt(np.mean(y * y)))], dtype=np.float32)
    frames = np.lib.stride_tricks.sliding_window_view(pad, win)[::hop][:n]
    return np.sqrt(np.mean(frames * frames, axis=1)).astype(np.float32)


def melody_notes(path: Path, grid: Grid) -> tuple[list[dict[str, Any]], float]:
    from .third_party.rmvpe.model import RMVPE

    y = _load_mono(path, _RMVPE_SR)
    model = RMVPE(str(rmvpe_path()))
    f0, conf = model.infer(y, thred=CONF_THRESHOLD)
    hop = _RMVPE_HOP
    rms = _rms_frames(y, hop, hop * 2)
    n = min(len(f0), len(conf), len(rms))
    times = np.arange(n) * (hop / _RMVPE_SR)
    notes = curve_to_notes(times[:n], f0[:n], conf[:n], rms[:n], grid)
    voiced = conf[:n] >= CONF_THRESHOLD
    mean_conf = float(conf[:n][voiced].mean()) if voiced.any() else 0.0
    return notes, mean_conf


def bass_notes(path: Path, grid: Grid) -> tuple[list[dict[str, Any]], float]:
    import librosa

    sr = 22050
    y = _load_mono(path, sr)
    hop = sr // 100  # 10 ms
    f0, voiced_flag, voiced_probs = librosa.pyin(
        y,
        fmin=float(librosa.note_to_hz("B0")),
        fmax=float(librosa.note_to_hz("G3")),
        sr=sr,
        hop_length=hop,
    )
    f0 = np.nan_to_num(np.asarray(f0, dtype=float), nan=0.0)
    conf = np.asarray(voiced_probs, dtype=float)
    conf = np.where(np.asarray(voiced_flag), conf, 0.0)
    rms = _rms_frames(y, hop, hop * 2)
    n = min(len(f0), len(conf), len(rms))
    times = np.arange(n) * (hop / sr)
    notes = curve_to_notes(times[:n], f0[:n], conf[:n], rms[:n], grid, conf_min=0.1)
    voiced = conf[:n] > 0.1
    mean_conf = float(conf[:n][voiced].mean()) if voiced.any() else 0.0
    return notes, mean_conf
