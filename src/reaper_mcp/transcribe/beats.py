"""拍と小節の頭（Beat This! ``final0``）。"""

from __future__ import annotations

from pathlib import Path

from .timegrid import Grid, build_grid

__all__ = ["detect", "device_name", "warmup"]


def device_name() -> str:
    import torch

    return "cuda" if torch.cuda.is_available() else "cpu"


def warmup() -> None:
    from beat_this.inference import File2Beats

    File2Beats(checkpoint_path="final0", device=device_name(), dbn=False)


def detect(path: Path, duration: float) -> Grid:
    from beat_this.inference import File2Beats

    model = File2Beats(checkpoint_path="final0", device=device_name(), dbn=False)
    beats, downbeats = model(str(path))
    beat_list = [float(t) for t in beats]
    down_list = [float(t) for t in downbeats]
    return build_grid(beat_list, down_list, duration)
