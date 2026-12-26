"""L2 ツール: 更新の確認（読み取り専用）。

ここでは**更新を実行しない**。配布元（GitHub Releases）を調べて、いま動いている版と
最新安定版を比べるだけ。更新そのものは AI 側では行わず、利用者に ``update.bat`` を
実行してもらう（REAPER と MCP を終了してから）。docs/UPDATE.md を参照。

実際の照会は ``scripts/update.py --check``（標準ライブラリだけで動く更新コア）を
``sys.executable -I`` のサブプロセスで呼ぶ。MCP サーバのプロセス空間にネットワーク処理を
混ぜず、更新コアを「配布物と同一のロジック」に保つのが狙い。サーバ起動時には
ネットワークに一切触れない（自動照会もしない）。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from .registry import READ_ONLY_OPEN_WORLD, ToolContext, tool

__all__ = ["check_for_updates", "UPDATE_TIMEOUT"]

#: ``scripts/update.py --check`` のタイムアウト（秒）。ネット到達は 30 秒で打ち切る。
UPDATE_TIMEOUT = 30

#: ``scripts/update.py`` が返す ``check()`` のトップレベルキー（docstring の契約）。
#: このうちわからないもの・将来増えたものは素通しでそのまま返す。ここに並べるのは
#: 「LLM に見せる説明」と「値を渡す順序」を安定させるため。
_CHECK_KEYS = (
    "up_to_date",
    "update_available",
    "current_version",
    "latest_version",
    "latest_tag",
    "release_name",
    "release_notes",
    "asset",
    "error",
)


def _repo_root() -> Path:
    """``src/reaper_mcp/tools/_update.py`` から 3 段上（``<ROOT>``）。``update.py`` と同じ。"""
    return Path(__file__).resolve().parents[3]


def _update_script() -> Path:
    return _repo_root() / "scripts" / "update.py"


def _current_version() -> str:
    # パッケージの版（pyproject.toml と揃える）。update.py 側の _local_version() でも
    # 同じ値を読むが、ここでは import 済みの定数をそのまま使う。
    from .. import __version__

    return __version__


def _check_subprocess() -> dict[str, Any]:
    """``scripts/update.py --check`` を呼び、JSON dict を返す（失敗は ``error`` に入れる）。"""
    script = _update_script()
    if not script.is_file():
        return {
            "current_version": _current_version(),
            "latest_version": None,
            "update_available": False,
            "release_notes": None,
            "error": f"更新スクリプトが見つかりません: {script}",
        }

    try:
        proc = subprocess.run(
            [sys.executable, "-I", str(script), "--check"],
            cwd=str(_repo_root()),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=UPDATE_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return {
            "current_version": _current_version(),
            "latest_version": None,
            "update_available": False,
            "release_notes": None,
            "error": f"更新の確認がタイムアウトしました（{UPDATE_TIMEOUT} 秒）。",
        }
    except OSError as exc:
        return {
            "current_version": _current_version(),
            "latest_version": None,
            "update_available": False,
            "release_notes": None,
            "error": f"更新スクリプトを実行できません: {exc}",
        }

    # 非 0 でも JSON を返してくる（check は ``error`` に折り返す契約）。stdout を最優先で
    # 読む。stdout が JSON でなければ stderr / 終了コードから理由を作る。
    text = (proc.stdout or "").strip()
    if not text:
        detail = (proc.stderr or "").strip() or f"exit {proc.returncode}"
        return {
            "current_version": _current_version(),
            "latest_version": None,
            "update_available": False,
            "release_notes": None,
            "error": f"更新の確認が空で終了しました: {detail}",
        }
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        detail = (proc.stderr or "").strip() or f"exit {proc.returncode}"
        return {
            "current_version": _current_version(),
            "latest_version": None,
            "update_available": False,
            "release_notes": None,
            "error": f"更新の確認の応答が読めませんでした: {detail}",
        }


@tool(
    annotations=READ_ONLY_OPEN_WORLD,
    timeout="update",
    name="check_for_updates",
)
def check_for_updates(ctx: ToolContext) -> dict[str, Any]:
    """reaper-mcp の更新を確認する（読み取り専用。更新は実行しない）。

    いまの版と、GitHub Releases の最新安定版を比べて
    ``current_version`` / ``latest_version`` / ``update_available`` /
    ``release_notes``（日本語）を返す。更新が必要でもここでは何も変更しない。
    **ユーザーに REAPER と MCP を終了してもらい、フォルダ内の ``update.bat`` を
    実行するよう案内すること**（AI 側では更新しない。ネットワークに自動では触れない）。
    """
    info = _check_subprocess()
    # 契約キーのうち欠けているもの（古い update.py など）は None で埋め、順序を安定させる。
    out: dict[str, Any] = {}
    for key in _CHECK_KEYS:
        out[key] = info.get(key)
    # update.py がまだ知らない追加キーも素通しで返す（前方互換）。
    for key, value in info.items():
        out.setdefault(key, value)
    return out
