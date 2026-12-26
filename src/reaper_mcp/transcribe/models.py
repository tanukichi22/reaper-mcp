"""学習済み重みのダウンロード。"""

from __future__ import annotations

import urllib.request
from pathlib import Path

from .cache import models_dir

__all__ = [
    "BTC_CL_NAME",
    "RMVPE_NAME",
    "HTDEMUCS_NAME",
    "MODEL_URLS",
    "MODEL_NOTICES",
    "btc_path",
    "rmvpe_path",
    "download",
    "download_all",
    "status",
]

BTC_CL_NAME = "btc_model_best.pth"
RMVPE_NAME = "rmvpe.pt"
HTDEMUCS_NAME = "htdemucs.yaml"

MODEL_URLS = {
    BTC_CL_NAME: "https://raw.githubusercontent.com/ptnghia-j/ChordMini/main/checkpoints/btc_model_best.pth",
    RMVPE_NAME: "https://huggingface.co/lj1995/VoiceConversionWebUI/resolve/main/rmvpe.pt",
}

#: doctor で出す学習データの記録。重みのライセンスはいずれも MIT。
MODEL_NOTICES = (
    (
        "htdemucs",
        "MIT（Demucs）",
        "MUSDB18-HQ（Zenodo other-nc。MedleyDB の CC BY-NC-SA 4.0 などを含む）＋ 独自 800 曲",
    ),
    (
        "Beat This! final0",
        "MIT",
        "16 データセット（ASAP / Filosax / Candombe / RWC など。非商用・研究限定を含む）",
    ),
    (
        "BTC CL（ChordMini）",
        "MIT",
        "BTC のラベル ＋ FMA / DALI / MAESTRO（CC BY-NC-SA 4.0）/ Isophonics / Billboard / RWC Pop / USPop",
    ),
    (
        "RMVPE（RVC rmvpe.pt）",
        "MIT",
        "yxlllc/RMVPE の README に MIR-1K と PTDB の混合 ＋ M4Singer の合成。この重みがそれかは未確認",
    ),
)


def btc_path() -> Path:
    return models_dir() / BTC_CL_NAME


def rmvpe_path() -> Path:
    return models_dir() / RMVPE_NAME


def _fetch(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "reaper-mcp"})
    with urllib.request.urlopen(req, timeout=120) as resp, tmp.open("wb") as out:
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            out.write(chunk)
    tmp.replace(dest)


def download(name: str) -> Path:
    if name not in MODEL_URLS:
        raise ValueError(f"知らないモデルです: {name}")
    dest = models_dir() / name
    if dest.is_file() and dest.stat().st_size > 1000:
        return dest
    _fetch(MODEL_URLS[name], dest)
    return dest


def download_all(*, with_runtime: bool = True) -> list[str]:
    """BTC CL と RMVPE を取る。with_runtime なら Beat This! と htdemucs も初回ダウンロードする。"""
    done = [download(BTC_CL_NAME).name, download(RMVPE_NAME).name]
    if not with_runtime:
        return done
    from .beats import warmup as beat_warmup
    from .separate import warmup as sep_warmup

    beat_warmup()
    done.append("Beat This! final0")
    sep_warmup()
    done.append("htdemucs")
    return done


def status() -> dict[str, bool]:
    return {
        "btc_cl": btc_path().is_file() and btc_path().stat().st_size > 1000,
        "rmvpe": rmvpe_path().is_file() and rmvpe_path().stat().st_size > 1000,
    }
