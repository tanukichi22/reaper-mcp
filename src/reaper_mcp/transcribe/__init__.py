"""採譜。追加インストール ``[transcribe]``。

**この ``__init__`` は torch を import しない。** 入っているかは ``find_spec`` で見る。
サーバは ``cache.py`` / ``jobs.py`` だけを import し、モデルの実行は子プロセス（``worker``）に任せる。
"""

from __future__ import annotations

import importlib.util

__all__ = ["INSTALL_HINT", "available", "missing_dependency"]

INSTALL_HINT = (
    "参考曲の採譜には追加パッケージが要ります。"
    'リポジトリで uv pip install -e ".[transcribe]" --torch-backend=auto を実行して、'
    "MCP サーバを再起動してください。"
    "uv sync --extra transcribe や uv run --extra transcribe は使わないでください"
    "（PyPI の CPU 版 torch に置き換わります）"
)


def available() -> bool:
    """``[transcribe]`` が入っていれば True。torch そのものは import しない。"""
    return importlib.util.find_spec("torch") is not None


def missing_dependency() -> str | None:
    """使えなければ入れ方を書いた文を、使えれば None を返す。"""
    if available():
        return None
    return INSTALL_HINT
