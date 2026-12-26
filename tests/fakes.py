"""テストダブル: REAPER なしで ops の Lua 生成を検証する。"""

from __future__ import annotations

from typing import Any

from reaper_mcp.core.luagen import BODY_END, BODY_MARKER
from reaper_mcp.transport.base import Transport


def lua_body(chunk: str) -> str:
    """チャンクから PRELUDE を除いた本体を取り出す。

    PRELUDE の ``track_summary`` は ``D_VOL`` ``D_PAN`` などを **必ず読む** ので、
    チャンク全文に対して「この属性に触れていない」と表明すると常に失敗する。
    「何を書き込んだか」を検証するときは必ずこちらを使う。
    """
    return chunk.split(BODY_MARKER, 1)[-1].rsplit(BODY_END, 1)[0]


class FakeTransport(Transport):
    """送られた Lua を記録し、決め打ちの結果を返す Transport。"""

    def __init__(self, result: Any | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.result = result if result is not None else {}

    @property
    def last_lua(self) -> str:
        return self.calls[-1]["lua"]

    @property
    def last_body(self) -> str:
        """PRELUDE を除いた本体部分。lua_body() 参照。"""
        return lua_body(self.last_lua)

    @property
    def last_undo(self) -> str | None:
        return self.calls[-1]["undo"]

    def call(self, lua: str, *, undo: str | None = None, timeout: float | None = None) -> Any:
        self.calls.append({"lua": lua, "undo": undo, "timeout": timeout})
        return self.result

    def is_alive(self) -> bool:
        return True


class ScriptedTransport(Transport):
    """呼び出しごとに違う結果を返す Transport。

    ``render`` のように **1 ツールで往復が複数ある** ops を、
    REAPER 無しで検証するために使う（解決 / 照合 / 実行）。
    """

    def __init__(self, results: list[Any]) -> None:
        self.results = list(results)
        self.calls: list[dict[str, Any]] = []

    @property
    def bodies(self) -> list[str]:
        return [lua_body(call["lua"]) for call in self.calls]

    def call(self, lua: str, *, undo: str | None = None, timeout: float | None = None) -> Any:
        self.calls.append({"lua": lua, "undo": undo, "timeout": timeout})
        if not self.results:
            raise AssertionError(f"{len(self.calls)} 回目の呼び出しに対する結果が用意されていない")
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def is_alive(self) -> bool:
        return True
