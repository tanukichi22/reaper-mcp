"""子プロセスの入口。②〜⑧を実行してキャッシュに書く。"""

from __future__ import annotations

import argparse
import sys
import traceback
from pathlib import Path
from typing import Any

from .cache import write_json
from .timegrid import grid_to_dict

__all__ = ["run", "main"]


def run(source: Path, job: Path) -> None:
    write_json(job / "status.json", {"status": "running", "source": str(source)})
    try:
        result = _pipeline(source, job)
        write_json(job / "result.json", result)
        write_json(job / "summary.json", result["summary"])
        write_json(job / "status.json", {"status": "done", "source": str(source)})
    except Exception as exc:
        write_json(
            job / "status.json",
            {
                "status": "error",
                "source": str(source),
                "error": f"{type(exc).__name__}: {exc}",
                "trace": traceback.format_exc(),
            },
        )
        raise


def _pipeline(source: Path, job: Path) -> dict[str, Any]:
    import soundfile as sf

    from ..analysis.result import confidence_level, estimate
    from .beats import detect as detect_beats
    from .chord_model import detect_segments
    from .chords import (
        apply_slash,
        estimate_from_chords,
        group_bar_chords,
        assign_to_beats,
        summary_chords,
    )
    from .models import download
    from .pitch import bass_notes, melody_notes
    from .separate import STEMS, has_vocals, separate, stem_rms
    from .structure import label_sections

    download("btc_model_best.pth")
    download("rmvpe.pt")

    info = sf.info(str(source))
    duration = float(info.duration)

    stems_dir = job / "stems"
    cached = all((stems_dir / f"{name}.wav").is_file() for name in STEMS)
    if cached:
        stems = {name: stems_dir / f"{name}.wav" for name in STEMS}
    else:
        raw = separate(source, stems_dir)
        stems = {}
        for name, path in raw.items():
            dest = stems_dir / f"{name}.wav"
            if path.resolve() != dest.resolve():
                dest.write_bytes(path.read_bytes())
            stems[name] = dest

    grid = detect_beats(source, duration)
    segments, chord_prob = detect_segments(source)
    assigned = assign_to_beats(segments, grid)

    chroma = _chroma_mix(stems["other"], stems["bass"])
    key = estimate_from_chords(assigned, chroma)
    if key is None:
        key = estimate(
            [{"key": "C major", "score": 0.0}],
            confidence="low",
            method="chords+chroma",
        )

    vocal = has_vocals(stems, source)
    melody_src = source if vocal else stems["other"]
    melody, melody_conf = melody_notes(melody_src, grid)
    bass, bass_conf = bass_notes(stems["bass"], grid)
    grouped = apply_slash(group_bar_chords(assigned, grid), bass, grid)

    features, voc_flags, energies, bar_chords = _bar_features(
        grid, grouped, stems, vocal
    )
    sections = label_sections(features, vocals=voc_flags, energy=energies, chords=bar_chords)
    for sec in sections:
        start, end = (int(x) for x in sec["bars"].split("-"))
        sec["chords"] = [summary_chords(grouped, n) for n in range(start, end + 1)]

    tempo = estimate(
        [{"bpm": grid.tempo_bpm}],
        confidence=grid.tempo_confidence,
        method="beat_this",
        double_or_half=False,
    )
    tempo["stable"] = grid.tempo_stable

    summary = {
        "id": job.name,
        "status": "done",
        "source": {"file": str(source), "seconds": round(duration, 1)},
        "pickup": grid.pickup,
        "key": key,
        "tempo": tempo,
        "time_signature": grid.time_signature,
        "sections": sections,
        "parts": {
            "melody": _part_span(melody),
            "bass": _part_span(bass),
        },
        "confidence": {
            "chords": confidence_level(chord_prob, high=0.75, mid=0.5),
            "melody": confidence_level(melody_conf, high=0.35, mid=0.12),
            "bass": confidence_level(bass_conf, high=0.8, mid=0.5),
        },
    }
    return {
        "summary": summary,
        "grid": grid_to_dict(grid),
        "melody": melody,
        "bass": bass,
        "chords": grouped,
        "has_vocals": vocal,
    }


def _chroma_file(path: Path) -> list[float]:
    import librosa
    import numpy as np

    y, sr = librosa.load(str(path), sr=22050, mono=True, duration=None)
    if y.size == 0:
        return [0.0] * 12
    chroma = librosa.feature.chroma_cqt(y=y, sr=sr)
    vec = chroma.mean(axis=1)
    return [float(v) for v in vec]


def _chroma_mix(other: Path, bass: Path) -> list[float]:
    a, b = _chroma_file(other), _chroma_file(bass)
    return [x + y for x, y in zip(a, b, strict=True)]


def _bar_features(grid, grouped, stems, vocal_song: bool):
    """小節ごとのクロマ・パート音量・ボーカル有無。"""
    import librosa
    import numpy as np
    import soundfile as sf

    from .chords import summary_chords

    hop = 512
    sr_c = 22050
    other_y, _ = librosa.load(str(stems["other"]), sr=sr_c, mono=True)
    bass_y, _ = librosa.load(str(stems["bass"]), sr=sr_c, mono=True)
    n = max(int(other_y.size), int(bass_y.size))
    mix = np.zeros(n, dtype=np.float32)
    mix[: other_y.size] += other_y.astype(np.float32)
    mix[: bass_y.size] += bass_y.astype(np.float32)
    chroma = (
        librosa.feature.chroma_cqt(y=mix, sr=sr_c, hop_length=hop)
        if mix.size
        else np.zeros((12, 1), dtype=np.float32)
    )

    audio: dict[str, tuple[np.ndarray, int]] = {}
    for name, path in stems.items():
        with sf.SoundFile(str(path)) as f:
            sr = int(f.samplerate)
            block = f.read(dtype="float32", always_2d=True)
            audio[name] = (block.mean(axis=1), sr)

    features = []
    voc_flags = []
    energies = []
    bar_chords = []
    for bar in grid.bars:
        bar_chords.append(summary_chords(grouped, bar.number))
        a = max(0, int(bar.start * sr_c / hop))
        b = max(a + 1, int(bar.end * sr_c / hop))
        slice_ = chroma[:, a : min(b, chroma.shape[1])]
        vec = slice_.mean(axis=1) if slice_.size else np.zeros(12)
        vec = [float(v) if np.isfinite(v) else 0.0 for v in vec]
        rms: dict[str, float] = {}
        for stem, (y, ssr) in audio.items():
            i0 = max(0, int(bar.start * ssr))
            i1 = min(y.size, max(i0 + 1, int(bar.end * ssr)))
            chunk = y[i0:i1]
            rms[stem] = float(np.sqrt(np.mean(chunk * chunk))) if chunk.size else 0.0
        mix_rms = max(sum(rms.values()), 1e-12)
        voc = bool(vocal_song) and rms.get("vocals", 0.0) / mix_rms >= 0.03
        vec.extend(
            [
                rms.get("vocals", 0.0) / mix_rms,
                rms.get("drums", 0.0) / mix_rms,
                rms.get("bass", 0.0) / mix_rms,
                1.0 if voc else 0.0,
                bar.n_beats / 4.0,
            ]
        )
        features.append(vec)
        voc_flags.append(voc)
        energies.append(mix_rms)
    return features, voc_flags, energies, bar_chords


def _part_span(notes: list[dict[str, Any]]) -> dict[str, Any]:
    if not notes:
        return {"bars": "", "notes": 0}
    bars = []
    for n in notes:
        start = n.get("start")
        if start:
            bars.append(int(str(start).split(".", 1)[0]))
    if not bars:
        return {"bars": "", "notes": len(notes)}
    return {"bars": f"{min(bars)}-{max(bars)}", "notes": len(notes)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="reaper-mcp-transcribe-worker")
    parser.add_argument("--job", required=True, help="ジョブディレクトリ")
    parser.add_argument("--file", required=True, help="入力の音声ファイル")
    args = parser.parse_args(argv)
    source = Path(args.file)
    job = Path(args.job)
    if not source.is_file():
        write_json(
            job / "status.json",
            {"status": "error", "error": f"ファイルがありません: {source}"},
        )
        return 2
    try:
        run(source, job)
    except Exception:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
