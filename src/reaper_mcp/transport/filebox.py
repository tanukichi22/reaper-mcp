"""既定の Transport: ファイル IPC。

ポート不要・ファイアウォール不要・REAPER 側の追加依存ゼロ。
往復のレイテンシは ``defer``（約 30fps）待ちが支配的で、期待値はおよそ 16ms。

  <mailbox>/req/<id>.req   Python が書く（.part → os.replace で原子的）
  <mailbox>/res/<id>.res   Lua が書く（.part → os.rename、id 一意なので衝突なし）
  <mailbox>/heartbeat      Lua が毎秒更新
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

from .base import BridgeError, BridgeNotRunning, BridgeTimeout, LuaError, Transport

__all__ = ["FileboxTransport"]

_START_HINT = (
    "REAPER 側のブリッジが動いていません。\n"
    "  - install.bat で入れた場合: REAPER を起動する（起動済みなら、一度終了して起動し直す）\n"
    "  - 手動で入れた場合: REAPER の Actions > Show action list で 'reaper_mcp_bridge.lua' を実行する\n"
    "  - まだ入れていない場合: Windows は install.bat、それ以外は `reaper-mcp install-bridge` を実行する\n"
    "動いているかは `reaper-mcp doctor` で確かめられます"
)


#: heartbeat が無いとき、本当に止まったと決めるまで見直す秒数
HEARTBEAT_GAP = 0.3


class FileboxTransport(Transport):
    def __init__(
        self,
        mailbox: Path,
        *,
        timeout: float = 10.0,
        poll_interval: float = 0.002,
        heartbeat_max_age: float = 5.0,
    ) -> None:
        self.mailbox = Path(mailbox)
        self.req_dir = self.mailbox / "req"
        self.res_dir = self.mailbox / "res"
        self.heartbeat = self.mailbox / "heartbeat"
        self.timeout = timeout
        self.poll_interval = poll_interval
        self.heartbeat_max_age = heartbeat_max_age

    # ------------------------------------------------------------------ 状態

    def heartbeat_age(self) -> float | None:
        """heartbeat の経過秒。ファイルが無ければ None。"""
        try:
            return max(0.0, time.time() - self.heartbeat.stat().st_mtime)
        except OSError:
            return None

    def is_alive(self) -> bool:
        """**今この瞬間** 応答できそうか（heartbeat の鮮度で判定）。

        `ping` と `doctor` が使う。`call()` はこれでは判断しない —— レンダリング中は
        生きていても heartbeat が止まるので、古さを送信の可否に使うと誤検出になる。
        """
        age = self.heartbeat_age()
        return age is not None and age <= self.heartbeat_max_age

    def is_running(self) -> bool:
        """ブリッジのプロセスが在るか（heartbeat ファイルの**有無**で判定）。

        bridge.lua は `atexit` で heartbeat を消す。つまり ——

        - ファイルが無い     = 止まっている（起動していないか、**正常に**終了した）
        - ファイルが在るが古い = **ブロック中**（レンダリング等）か、REAPER の異常終了。
          この 2 つは区別できない（異常終了では `atexit` が走らないので heartbeat が残る）
        - ファイルが在って新しい = 正常

        1800 秒ぶんのレンダリング 6.45 秒の間、heartbeat の経過秒は 1:1 で増え続け、
        `Main_OnCommand` が返った 50ms 後に復帰した（実測）。
        """
        # ブリッジは毎秒「消して → 置き直す」ので、動いていても一瞬だけ無いことがある
        # （実測で最長 1ms。ウイルス対策が挟まると延びる）。1 回見ただけで止まったと言わない
        deadline = time.monotonic() + HEARTBEAT_GAP
        while not self.heartbeat.exists():
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)
        return True

    def bridge_info(self) -> dict[str, Any] | None:
        try:
            return json.loads(self.heartbeat.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    # ------------------------------------------------------------------ 呼び出し

    def call(self, lua: str, *, undo: str | None = None, timeout: float | None = None) -> Any:
        if not self.req_dir.is_dir():
            raise BridgeNotRunning(
                f"mailbox が見つかりません: {self.mailbox}\n\n{_START_HINT}"
            )
        # **古さでは弾かない。** ブロック中（レンダリング等）と停止中を分けるのは
        # heartbeat ファイルの有無で、古さではない。
        # 古い heartbeat で送信を拒むと、レンダリングの裏で出した呼び出しが
        # 「ブリッジが動いていません」になる（実測）。
        if not self.is_running():
            raise BridgeNotRunning(_START_HINT)

        if undo is not None and "\n" in undo:
            raise ValueError("undo の説明に改行は含められません")

        limit = self.timeout if timeout is None else timeout
        request_id = uuid.uuid4().hex
        payload = f"{request_id}\n{undo or ''}\n{lua}".encode("utf-8")

        part = self.req_dir / f"{request_id}.part"
        final = self.req_dir / f"{request_id}.req"
        response = self.res_dir / f"{request_id}.res"

        part.write_bytes(payload)
        os.replace(part, final)  # 原子的。Lua が中途半端なファイルを読むことはない

        started = time.monotonic()
        deadline = started + limit
        sharing_violations = 0
        try:
            while True:
                try:
                    raw = response.read_bytes()
                except FileNotFoundError:
                    pass  # まだ返ってきていない
                except PermissionError:
                    # Windows 固有: ブリッジ側の rename と読み取りが競合すると
                    # 一時的に共有違反になる。ウイルス対策やインデクサでも起こる。
                    # 「まだ来ていない」のと同じ扱いで再試行する。
                    sharing_violations += 1
                else:
                    try:
                        response.unlink()
                    except OSError:
                        pass  # 消せなくても致命的ではない。sweep() が後で回収する
                    return self._unwrap(raw, time.monotonic() - started)

                if time.monotonic() >= deadline:
                    break
                time.sleep(self.poll_interval)
        finally:
            try:
                final.unlink(missing_ok=True)
            except OSError:
                pass

        if not self.is_running():
            # heartbeat ごと消えている = atexit が走った = 本当に止まった
            raise BridgeNotRunning(
                f"応答待ちの間にブリッジが停止しました。\n\n{_START_HINT}"
            )

        age = self.heartbeat_age()
        if age is not None and age > self.heartbeat_max_age:
            # heartbeat は在るが古い。ここで「ブリッジが停止した」と断言すると
            # ユーザーに不要な再起動をさせる（実測した誤診断）。
            # 逆に「動いています」と断言してもいけない —— **異常終了では atexit が
            # 走らず heartbeat が残る**（実測。REAPER が落ちたまま 44 分残っていた）。
            # 断定せず、見分けられる場所（画面）を案内する。
            message = (
                f"ブリッジが {limit:.1f} 秒以内に応答しませんでした。\n"
                f"REAPER は {age:.1f} 秒前から応答していません。次のどちらかです。\n"
                "  * レンダリングやモーダルダイアログでメインスレッドが止まっている\n"
                "    → 時間を置けば返ってきます。ダイアログが出ていれば閉じてください\n"
                "  * REAPER が異常終了した（heartbeat は残ります）\n"
                "    → REAPER を起動し直し、ブリッジのアクションを実行してください\n"
                "REAPER の画面を見れば見分けられます。先に画面を確認してください。\n"
                "※ この呼び出しは取り消されていない可能性があります"
                "（REAPER が動き出したときに実行されることがあります）。"
            )
        else:
            message = (
                f"ブリッジが {limit:.1f} 秒以内に応答しませんでした。\n"
                "重い処理（レンダリング等）なら timeout を延ばしてください。"
            )
        if sharing_violations:
            message += (
                f"\n※ 応答ファイルの読み取りが {sharing_violations} 回ブロックされました。"
                f"\n  ウイルス対策ソフトが {self.mailbox} を監視対象から外せないか確認してください。"
            )
        raise BridgeTimeout(message)

    @staticmethod
    def _unwrap(raw: bytes, elapsed: float) -> Any:
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise BridgeError(f"ブリッジの応答が壊れています: {exc}") from exc

        if not obj.get("ok"):
            raise LuaError(obj.get("error") or "REAPER 側で不明なエラーが発生しました")

        result = obj.get("result")
        if isinstance(result, dict):
            # 計測値。往復 = Python 視点、reaper_ms = REAPER 内の実行時間
            result.setdefault("_timing_ms", round(elapsed * 1000, 2))
            result.setdefault("_reaper_ms", obj.get("ms"))
        return result

    # ------------------------------------------------------------------ 保守

    def sweep(self) -> int:
        """取り残されたリクエスト／レスポンスを掃除する。削除した数を返す。"""
        removed = 0
        for directory in (self.req_dir, self.res_dir):
            if not directory.is_dir():
                continue
            for path in directory.iterdir():
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    pass
        return removed
