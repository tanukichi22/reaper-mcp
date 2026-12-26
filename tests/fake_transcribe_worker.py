"""テスト用の採譜 worker。本物のモデルは使わない。"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "src"))

from reaper_mcp.transcribe.cache import write_json  # noqa: E402
from reaper_mcp.transcribe.timegrid import build_grid, grid_to_dict  # noqa: E402


def _result(source: Path, job: Path) -> dict:
    beats = [i * 0.5 for i in range(16)]
    downs = [0.0, 2.0, 4.0, 6.0]
    grid = build_grid(beats, downs, 8.0)
    chords = [
        {"chord": "Am7", "start": "1.1.0", "len": "1 bar", "bar": 1},
        {"chord": "F", "start": "2.1.0", "len": "2 beats", "bar": 2},
        {"chord": "G", "start": "2.3.0", "len": "2 beats", "bar": 2},
        {"chord": "C", "start": "3.1.0", "len": "1 bar", "bar": 3},
        {"chord": "G", "start": "4.1.0", "len": "1 bar", "bar": 4},
    ]
    melody = [
        {"note": "E4", "start": "1.1.0", "len": "1/8"},
        {"note": "G4", "start": "1.1.480", "len": "1/8"},
        {"note": "A4", "start": "1.2.0", "len": "1/4"},
    ]
    bass = [
        {"note": "A1", "start": "1.1.0", "len": "1 beat"},
        {"note": "A1", "start": "1.2.0", "len": "1 beat"},
    ]
    summary = {
        "id": job.name,
        "status": "done",
        "source": {"file": str(source), "seconds": 8.0},
        "pickup": False,
        "key": {
            "candidates": [{"key": "A minor", "score": 0.82}, {"key": "C major", "score": 0.71}],
            "confidence": "mid",
            "method": "chords+chroma",
        },
        "tempo": {
            "candidates": [{"bpm": 120.0}],
            "double_or_half": False,
            "confidence": "high",
            "method": "beat_this",
            "stable": True,
        },
        "time_signature": "4/4",
        "sections": [
            {"label": "A", "bars": "1-2", "energy": "low", "vocals": False, "chords": ["Am7", "F G"]},
            {"label": "B", "bars": "3-4", "energy": "high", "vocals": True, "chords": ["C", "G"]},
        ],
        "parts": {"melody": {"bars": "1-1", "notes": 3}, "bass": {"bars": "1-1", "notes": 2}},
        "confidence": {"chords": "mid", "melody": "mid", "bass": "high"},
    }
    return {
        "summary": summary,
        "grid": grid_to_dict(grid),
        "melody": melody,
        "bass": bass,
        "chords": chords,
        "has_vocals": True,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--job", required=True)
    parser.add_argument("--file", required=True)
    args = parser.parse_args()
    job = Path(args.job)
    source = Path(args.file)
    mode = os.environ.get("FAKE_TRANSCRIBE_MODE", "done")
    write_json(job / "status.json", {"status": "running", "source": str(source)})
    if mode == "sleep":
        time.sleep(float(os.environ.get("FAKE_TRANSCRIBE_SLEEP", "8")))
    if mode == "crash":
        write_json(job / "status.json", {"status": "error", "error": "わざと落ちた"})
        return 1
    result = _result(source, job)
    write_json(job / "result.json", result)
    write_json(job / "summary.json", result["summary"])
    write_json(job / "status.json", {"status": "done", "source": str(source)})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
