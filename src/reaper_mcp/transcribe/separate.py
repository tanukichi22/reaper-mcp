"""分離（htdemucs）。"""

from __future__ import annotations

from pathlib import Path

from .cache import models_dir
from .models import HTDEMUCS_NAME

__all__ = ["STEMS", "separate", "warmup", "stem_rms", "has_vocals"]

STEMS = ("vocals", "drums", "bass", "other")
VOCALS_RATIO = 0.03  # mix の RMS の 3% 未満なら歌なし


#: 分離した音を soundfile が同じ形式の WAV に書ける入力。ほかは先に WAV に直す
_WAV_SUBTYPES = {"PCM_16", "PCM_24", "PCM_32", "FLOAT"}


def _load_separator(out_dir: Path):
    """htdemucs を読み込んだ Separator。**FFmpeg が無くても動く。**

    audio-separator は起動時に FFmpeg の有無を確かめ、無ければ止まる。使うのは pydub で
    書き出すときだけなので、soundfile で書き出し、確認は飛ばす。
    """
    from audio_separator.separator import Separator

    class _Separator(Separator):
        def check_ffmpeg_installed(self) -> None:
            pass

    sep = _Separator(
        model_file_dir=str(models_dir()),
        output_dir=str(out_dir),
        output_format="WAV",
        use_soundfile=True,
    )
    sep.load_model(model_filename=HTDEMUCS_NAME)
    return sep


def _separable(path: Path, out_dir: Path) -> Path:
    """soundfile は入力と同じ形式で書き出すので、MP3 などは先に 16bit の WAV に直す。"""
    import soundfile as sf

    try:
        if sf.info(str(path)).subtype in _WAV_SUBTYPES:
            return path
    except sf.LibsndfileError:
        pass  # soundfile で読めない形式は librosa に任せる
    import librosa

    data, rate = librosa.load(str(path), sr=None, mono=False)
    dest = out_dir / "input.wav"
    sf.write(str(dest), data.T, int(rate), subtype="PCM_16")
    return dest


def warmup() -> None:
    _load_separator(models_dir())


def separate(path: Path, out_dir: Path) -> dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    source = _separable(path, out_dir)
    names = {
        "Vocals": "vocals",
        "Drums": "drums",
        "Bass": "bass",
        "Other": "other",
    }
    sep = _load_separator(out_dir)
    try:
        files = sep.separate(str(source), custom_output_names=names)
    except TypeError:
        files = sep.separate(str(source), names)
    mapping: dict[str, Path] = {}
    listed = files if isinstance(files, (list, tuple)) else list(files)
    for item in listed:
        p = Path(item)
        if not p.is_absolute():
            p = out_dir / p
        key = p.stem.lower()
        for stem in STEMS:
            if stem in key:
                mapping[stem] = p
                break
    missing = [s for s in STEMS if s not in mapping]
    if missing:
        # ファイル名にステム名が無いとき、並べ順で当てる
        if len(listed) >= 4 and not mapping:
            for stem, item in zip(STEMS, listed, strict=False):
                mapping[stem] = Path(item)
        else:
            raise RuntimeError(
                f"htdemucs の出力から {', '.join(missing)} を特定できませんでした。"
                f"出たファイル: {listed}"
            )
    return mapping


def stem_rms(path: Path) -> float:
    import soundfile as sf

    with sf.SoundFile(str(path)) as f:
        total = 0.0
        n = 0
        while True:
            block = f.read(65536, dtype="float32", always_2d=True)
            if not len(block):
                break
            mono = block.mean(axis=1)
            total += float((mono * mono).sum())
            n += mono.size
    return float((total / n) ** 0.5) if n else 0.0


def has_vocals(stems: dict[str, Path], mix: Path) -> bool:
    mix_rms = max(stem_rms(mix), 1e-12)
    return stem_rms(stems["vocals"]) >= VOCALS_RATIO * mix_rms
