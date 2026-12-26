"""インストーラーで配置したソースツリーに限ってキャッシュをローカルにする。"""

from __future__ import annotations

import os
from pathlib import Path

__all__ = ["MARKER_FILENAME", "find_marker", "apply", "local_cache_root"]

MARKER_FILENAME = ".reaper-mcp-local"

#: マーカーに書く読み替え（環境変数名 -> ローカル配下の相対パス）。
#: いずれも「呼び出し側が明示的に設定していなければ」ローカルに向ける。
#:
#: - REAPER_MCP_CACHE  : 採譜ジョブ + BTC CL / RMVPE / htdemucs / Beat This のモデル置き場
#:   （transcribe/cache.py と transcribe/separate.py が models_dir() 経由で使う）
#: - TORCH_HOME        : torch.hub / beat-this が落とす重み
#: - HF_HOME           : Hugging Face のキャッシュ（audio-separator / beat-this が使う場合）
#: - UV_CACHE_DIR      : uv のダウンロードキャッシュ
_LOCAL_ENV = {
    "REAPER_MCP_CACHE": "cache",
    "NUMBA_CACHE_DIR": "cache/numba",
    "MPLCONFIGDIR": "cache/matplotlib",
    "XDG_CACHE_HOME": "cache/xdg",
    "TORCH_HOME": os.path.join("cache", "torch"),
    "HF_HOME": os.path.join("cache", "huggingface"),
    "UV_CACHE_DIR": os.path.join("cache", "uv"),
}


def find_marker() -> Path | None:
    # 展開先/src/reaper_mcp/core/localenv.py。上位の別プロジェクトの印は使わない。
    marker = Path(__file__).resolve().parents[3] / MARKER_FILENAME
    return marker if marker.is_file() else None


def local_cache_root() -> Path | None:
    """ローカルキャッシュのルート（マーカーがあれば決める。無ければ None）。"""
    marker = find_marker()
    if marker is None:
        return None
    return marker.parent


def apply() -> None:
    """ローカル導入の印があれば、未設定のキャッシュ環境変数をローカルに向ける。

    追加 import をせず、標準ライブラリだけで完結する（起動時に誰もが通るため）。
    """
    root = local_cache_root()
    if root is None:
        return
    for name, sub in _LOCAL_ENV.items():
        if os.environ.get(name):
            continue  # 呼び出し側が既に設定済みなら尊重する
        os.environ[name] = str(root / sub)
