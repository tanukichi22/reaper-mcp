"""L1 ops: 生の Lua を実行する（`reaper_eval` の中身。脱出ハッチ）。

実測が前提:

* **中身の無い undo ブロックは REAPER の undo 履歴に積まれない**（7.62 実測）。
  だから読むだけのコードでも**常に undo ブロックで包む**。包まない経路を作らない
* **エラーの行番号は prelude（~2200 行）込みで返る。** 本体の 2 行目が
  ``mcp_chunk:2203:`` になる。そのまま渡すと LLM は自分のコードのどこか分からない
* サンドボックスからも ``reaper.ExecProcess`` と ``reaper.Main_OnCommand`` は見える。
  後者で任意のアクション（= 任意の ReaScript。io も os も使える）が走るので、
  **API 単位の遮断は成立しない。** 守りは起動フラグ ``--allow-eval`` に置く
"""

from __future__ import annotations

import re
from typing import Any

from ..core.luagen import build_chunk
from ..transport.base import LuaError, Transport

__all__ = ["eval_lua", "build_eval_chunk", "rewrite_error", "UNDO_PREFIX", "MAX_CODE_CHARS"]

UNDO_PREFIX = "MCP: eval"

#: 1 回に送れる Lua の長さ。これを超えるなら専用ツールか ops にすべき量。
MAX_CODE_CHARS = 65536

#: undo 履歴に出るラベルの長さ。長い説明は履歴の一覧で読めない。
MAX_LABEL_CHARS = 80

# **ユーザーのコードは関数で包む。** 包まないと、コードの `local` が prelude の
# トップレベル local（144 個）と同じ枠を食い、Lua 5.4 の上限 200 に当たって
# 「too many local variables」で落ちる —— 渡したコードのどこも悪くないのに。
_HEADER = "local function __mcp_eval()\n"
_FOOTER = "\nend\nreturn { result = __mcp_eval() }"

_CHUNK_POS = re.compile(r"mcp_chunk:(\d+):")
_AT_LINE = re.compile(r"(at line )(\d+)")
_NIL_CALL = re.compile(r"attempt to call a nil value")


def build_eval_chunk(code: str) -> tuple[str, int, int]:
    """チャンクと、エラー行を読み替えるための (オフセット, コードの行数) を返す。

    オフセットは生成したチャンクから**実測**する。prelude の行数を定数で持つと、
    prelude にヘルパを足した瞬間に全エラーの行番号が黙ってずれる。
    """
    chunk = build_chunk(_HEADER + code + _FOOTER)
    offset = chunk[: chunk.index(_HEADER) + len(_HEADER)].count("\n")
    return chunk, offset, code.count("\n") + 1


def _user_line(n: int, offset: int, lines: int) -> int | None:
    """チャンクの行番号 → 渡されたコードの行番号。prelude の中なら None。

    包み（`_HEADER` / `_FOOTER`）の行はコードの先頭か末尾に寄せる。
    閉じ忘れの `if` は `end` の足りない位置 = 包みの行で報告されるので。
    """
    if n < offset:
        return None
    return max(1, min(n - offset, lines))


def rewrite_error(message: str, offset: int, lines: int) -> str:
    """ブリッジのエラーの行番号を、LLM が書いたコードの行番号に直す。"""

    def chunk_pos(m: re.Match[str]) -> str:
        line = _user_line(int(m.group(1)), offset, lines)
        return f"prelude:{m.group(1)}:" if line is None else f"eval:{line}:"

    def at_line(m: re.Match[str]) -> str:
        line = _user_line(int(m.group(2)), offset, lines)
        return m.group(0) if line is None else f"{m.group(1)}{line}"

    out = _AT_LINE.sub(at_line, _CHUNK_POS.sub(chunk_pos, message))
    if _NIL_CALL.search(out):
        out += "（関数名を確認してください。reaper.* の API 名は大文字小文字も区別されます）"
    return out


def _undo_label(label: Any) -> str:
    if label is None:
        return UNDO_PREFIX
    if not isinstance(label, str):
        raise TypeError(f"label は文字列で指定してください: {label!r}")
    text = " ".join(label.split())[:MAX_LABEL_CHARS]
    return f"{UNDO_PREFIX}: {text}" if text else UNDO_PREFIX


def eval_lua(
    tr: Transport,
    code: Any,
    *,
    label: Any = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """REAPER 内で Lua を実行し、``return`` した値を ``{"result": ...}`` で返す。

    prelude のヘルパ（``resolve_track`` など）がそのまま使える。
    **必ず 1 つの undo ブロックになる**（``label`` は履歴に出る名前。省略可）。
    """
    if not isinstance(code, str):
        raise TypeError("code は Lua のソース文字列で指定してください")
    if not code.strip():
        raise ValueError("code が空です。実行する Lua を渡してください（値を返すなら return を書く）")
    if len(code) > MAX_CODE_CHARS:
        raise ValueError(
            f"code は {MAX_CODE_CHARS} 文字までです（{len(code)} 文字）。分けて呼んでください"
        )

    undo = _undo_label(label)
    chunk, offset, lines = build_eval_chunk(code)
    try:
        result = tr.call(chunk, undo=undo, timeout=timeout)
    except LuaError as exc:
        raise LuaError(rewrite_error(str(exc), offset, lines)) from None

    if not isinstance(result, dict):  # 包みが必ず table を返すので、来たら壊れている
        result = {}
    result.setdefault("result", None)  # return しなかった / nil を返した
    result["undo"] = undo
    return result
