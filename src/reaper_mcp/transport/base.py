"""L0: Transport の抽象。

プリミティブは ``call(lua) -> result`` ただ 1 つ。
これだけで ReaScript の全 API に到達できる（ラッパーを書く必要がない）。
"""

from __future__ import annotations

import abc
from typing import Any

__all__ = [
    "Transport",
    "BridgeError",
    "BridgeTimeout",
    "BridgeNotRunning",
    "LuaError",
]


class BridgeError(RuntimeError):
    """ブリッジとのやり取りに失敗した。"""


class BridgeNotRunning(BridgeError):
    """REAPER 側のブリッジスクリプトが動いていない。"""


class BridgeTimeout(BridgeError):
    """ブリッジは生きているが、制限時間内に応答が返らなかった。"""


class LuaError(BridgeError):
    """チャンクが REAPER 内でエラーを投げた（= 操作自体の失敗）。"""


class Transport(abc.ABC):
    @abc.abstractmethod
    def call(self, lua: str, *, undo: str | None = None, timeout: float | None = None) -> Any:
        """Lua チャンクを実行し、``return`` された値を Python の値として返す。

        Args:
            lua: 実行する Lua コード。値を返すなら ``return`` すること。
            undo: 指定すると REAPER 側で Undo ブロックに包む。
                  **書き込みを伴う操作では必ず指定する。**
            timeout: 秒。None なら Transport の既定値。
        """

    @abc.abstractmethod
    def is_alive(self) -> bool:
        """ブリッジが**今この瞬間**応答できそうか（heartbeat の鮮度で判定）。"""

    def is_running(self) -> bool:
        """ブリッジのプロセスが在るか。

        ``is_alive()`` との違いは「ブロック中」の扱い。REAPER はレンダリング中に
        メインスレッドを占有するので ``is_alive()`` は false になるが、
        ブリッジ自体は動いている。
        既定では区別しない。ファイル IPC のように区別できる Transport が上書きする。
        """
        return self.is_alive()

    def close(self) -> None:
        """後片付け。既定では何もしない。"""
