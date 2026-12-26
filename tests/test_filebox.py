"""FileboxTransport のテスト。

bridge.lua 側は別途 test_bridge_lua.py で検証済みなので、
ここでは **Python 側のファイル IPC の作法** だけを見る:
原子的な書き込み、ポーリング、タイムアウト、heartbeat 判定、後片付け。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

from reaper_mcp.transport.base import BridgeNotRunning, BridgeTimeout, LuaError
from reaper_mcp.transport.filebox import FileboxTransport


class FakeBridge:
    """REAPER の defer ループを模したスレッド。req を見つけたら res を書く。"""

    def __init__(self, mailbox: Path, *, responder=None, delay: float = 0.0):
        self.mailbox = mailbox
        self.req_dir = mailbox / "req"
        self.res_dir = mailbox / "res"
        self.req_dir.mkdir(parents=True, exist_ok=True)
        self.res_dir.mkdir(parents=True, exist_ok=True)
        self.heartbeat = mailbox / "heartbeat"
        self.responder = responder or (lambda lua, undo: {"echo": lua.strip()})
        self.delay = delay
        self.seen: list[tuple[str, str]] = []  # (lua, undo)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def beat(self) -> None:
        self.heartbeat.write_text("{}", encoding="utf-8")

    def start(self) -> None:
        self.beat()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    def _loop(self) -> None:
        while not self._stop.is_set():
            for req in sorted(self.req_dir.glob("*.req")):
                try:
                    payload = req.read_bytes().decode("utf-8")
                    req.unlink()
                except OSError:
                    continue

                request_id, undo, lua = payload.split("\n", 2)
                self.seen.append((lua, undo))
                if self.delay:
                    time.sleep(self.delay)

                try:
                    body = {"id": request_id, "ok": True, "ms": 1, "result": self.responder(lua, undo)}
                except Exception as exc:  # noqa: BLE001
                    body = {"id": request_id, "ok": False, "ms": 1, "error": str(exc)}

                target = self.res_dir / f"{request_id}.res"
                tmp = target.with_suffix(".part")
                tmp.write_text(json.dumps(body), encoding="utf-8")
                os.replace(tmp, target)

            self.beat()
            time.sleep(0.002)


@pytest.fixture
def mailbox(tmp_path: Path) -> Path:
    return tmp_path / "reaper_mcp_mailbox"


def test_raises_when_mailbox_missing(mailbox: Path):
    transport = FileboxTransport(mailbox)
    with pytest.raises(BridgeNotRunning, match="mailbox が見つかりません"):
        transport.call("return 1")


def test_raises_when_heartbeat_absent(mailbox: Path):
    (mailbox / "req").mkdir(parents=True)
    (mailbox / "res").mkdir(parents=True)
    transport = FileboxTransport(mailbox)
    assert transport.is_alive() is False
    with pytest.raises(BridgeNotRunning, match="Actions"):
        transport.call("return 1")


def _make_stale(bridge: FakeBridge, seconds: float = 3600.0) -> None:
    """heartbeat を「在るが古い」状態にする（= レンダリング中の REAPER）。"""
    bridge.beat()
    old = time.time() - seconds
    os.utime(bridge.heartbeat, (old, old))


def test_stale_heartbeat_is_not_alive_but_is_running(mailbox: Path):
    """古い heartbeat は「止まった」ではなく「ブロック中」。"""
    bridge = FakeBridge(mailbox)
    _make_stale(bridge)

    transport = FileboxTransport(mailbox)
    assert transport.is_alive() is False
    assert transport.is_running() is True


def test_heartbeat_being_replaced_is_still_running(mailbox: Path):
    """ブリッジは heartbeat を消してから置き直す。その隙間に見ても「止まった」と言わない。"""
    bridge = FakeBridge(mailbox)  # まだ起動していない = heartbeat は無い
    mailbox.mkdir(parents=True, exist_ok=True)
    timer = threading.Timer(0.05, lambda: bridge.heartbeat.write_text("{}", encoding="utf-8"))
    timer.start()
    try:
        assert FileboxTransport(mailbox).is_running() is True
    finally:
        timer.join()


def test_stale_heartbeat_still_sends(mailbox: Path):
    """レンダリング中に出した呼び出しは、ブロックが解けたら通る。

    実測では、6.4 秒のレンダリングの裏に出した呼び出しが
    送信前の `is_alive()` で `BridgeNotRunning` になっていた。**ブリッジは動いている。**
    """
    bridge = FakeBridge(mailbox, responder=lambda lua, undo: {"ok": 1})
    _make_stale(bridge)

    transport = FileboxTransport(mailbox, timeout=5.0)
    started = threading.Event()

    def unblock() -> None:
        # レンダリングが終わって defer が回り出したところ
        started.wait(timeout=5)
        time.sleep(0.05)
        bridge.start()

    waker = threading.Thread(target=unblock, daemon=True)
    waker.start()
    try:
        started.set()
        assert transport.call("return 1")["ok"] == 1
    finally:
        waker.join(timeout=5)
        bridge.stop()


def test_timeout_while_blocked_does_not_blame_the_bridge(mailbox: Path):
    """古い heartbeat でタイムアウトしたら「停止した」と言わない。"""
    bridge = FakeBridge(mailbox)
    _make_stale(bridge, seconds=12.3)

    transport = FileboxTransport(mailbox, timeout=0.15)
    with pytest.raises(BridgeTimeout) as excinfo:
        transport.call("return 1")

    message = str(excinfo.value)
    assert "応答していません" in message
    # 「止まった」とも「動いている」とも断言しない。
    # **異常終了でも heartbeat は残る**ので、ファイルからは見分けられない
    assert "メインスレッドが止まっている" in message
    assert "異常終了" in message
    assert "画面を確認" in message


def test_timeout_after_bridge_exits_says_it_stopped(mailbox: Path):
    """heartbeat ごと消えていたら、それは本当に止まっている（atexit が消す）。"""
    bridge = FakeBridge(mailbox)
    bridge.beat()

    transport = FileboxTransport(mailbox, timeout=0.15)

    def die() -> None:
        time.sleep(0.05)
        bridge.heartbeat.unlink()

    dying = threading.Thread(target=die, daemon=True)
    dying.start()
    try:
        with pytest.raises(BridgeNotRunning, match="ブリッジが停止しました"):
            transport.call("return 1")
    finally:
        dying.join(timeout=5)


def test_round_trip(mailbox: Path):
    bridge = FakeBridge(mailbox, responder=lambda lua, undo: {"tracks": 3})
    bridge.start()
    try:
        transport = FileboxTransport(mailbox, timeout=5.0)
        assert transport.is_alive() is True
        result = transport.call("return 1")
    finally:
        bridge.stop()

    assert result["tracks"] == 3
    assert "_timing_ms" in result  # 計測値が付与される
    assert result["_reaper_ms"] == 1


def test_undo_description_is_forwarded(mailbox: Path):
    bridge = FakeBridge(mailbox)
    bridge.start()
    try:
        FileboxTransport(mailbox).call("return 1", undo="MCP: set track (volume)")
    finally:
        bridge.stop()
    assert bridge.seen[0][1] == "MCP: set track (volume)"


def test_undo_with_newline_is_rejected(mailbox: Path):
    """undo 説明はプロトコルの 2 行目。改行が入るとフレーミングが壊れる。"""
    bridge = FakeBridge(mailbox)
    bridge.beat()
    transport = FileboxTransport(mailbox)
    with pytest.raises(ValueError, match="改行"):
        transport.call("return 1", undo="line1\nline2")


def test_multiline_lua_survives_framing(mailbox: Path):
    """Lua 本体は 3 行目以降の全部。改行を含んでも壊れないこと。"""
    bridge = FakeBridge(mailbox, responder=lambda lua, undo: {"lua": lua})
    bridge.start()
    lua = "local a = 1\nlocal b = 2\nreturn a + b"
    try:
        result = FileboxTransport(mailbox).call(lua)
    finally:
        bridge.stop()
    assert result["lua"] == lua


def test_lua_error_becomes_lua_error(mailbox: Path):
    def boom(lua, undo):
        raise RuntimeError("no track matching 'vocals'")

    bridge = FakeBridge(mailbox, responder=boom)
    bridge.start()
    try:
        with pytest.raises(LuaError, match="no track matching"):
            FileboxTransport(mailbox).call("return 1")
    finally:
        bridge.stop()


def test_timeout_raises_and_cleans_up(mailbox: Path):
    """応答が来なくても、リクエストファイルを残さないこと。"""
    bridge = FakeBridge(mailbox)
    bridge.beat()  # 生きているように見せるが、ループは回さない

    transport = FileboxTransport(mailbox, timeout=0.15)
    with pytest.raises(BridgeTimeout, match="応答しませんでした"):
        transport.call("return 1")

    assert list((mailbox / "req").iterdir()) == [], "リクエストファイルが残っている"


def test_concurrent_calls_do_not_cross_talk(mailbox: Path):
    """同時に投げても、それぞれ自分の応答を受け取ること。"""
    bridge = FakeBridge(mailbox, responder=lambda lua, undo: {"lua": lua.strip()}, delay=0.01)
    bridge.start()
    transport = FileboxTransport(mailbox, timeout=5.0)

    results: dict[int, str] = {}

    def worker(i: int) -> None:
        results[i] = transport.call(f"return {i}")["lua"]

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
    finally:
        bridge.stop()

    assert results == {i: f"return {i}" for i in range(8)}


def test_sweep_removes_leftovers(mailbox: Path):
    bridge = FakeBridge(mailbox)
    (mailbox / "req" / "old.req").write_text("x", encoding="utf-8")
    (mailbox / "res" / "old.res").write_text("y", encoding="utf-8")

    assert FileboxTransport(mailbox).sweep() == 2
    assert list((mailbox / "req").iterdir()) == []
    assert list((mailbox / "res").iterdir()) == []


def test_bridge_info_is_parsed(mailbox: Path):
    bridge = FakeBridge(mailbox)
    bridge.heartbeat.write_text('{"version":"0.1.0","reaper":"7.22/win64"}', encoding="utf-8")
    info = FileboxTransport(mailbox).bridge_info()
    assert info == {"version": "0.1.0", "reaper": "7.22/win64"}


def test_transient_permission_error_is_retried(mailbox: Path, monkeypatch):
    """Windows で rename と読み取りが競合したときに落ちないこと。

    実機では散発的にしか起きないので、ここでは決定的に再現させる。
    """
    bridge = FakeBridge(mailbox, responder=lambda lua, undo: {"ok": 1})
    bridge.start()

    real_read = Path.read_bytes
    calls = {"n": 0}

    def flaky_read(self: Path):
        if self.suffix == ".res":
            calls["n"] += 1
            if calls["n"] <= 3:
                raise PermissionError(13, "Permission denied")
        return real_read(self)

    monkeypatch.setattr(Path, "read_bytes", flaky_read)
    try:
        result = FileboxTransport(mailbox, timeout=5.0).call("return 1")
    finally:
        bridge.stop()

    assert result["ok"] == 1
    assert calls["n"] > 3, "PermissionError の再試行経路を通っていない"


def test_persistent_permission_error_reports_hint(mailbox: Path, monkeypatch):
    """恒久的にブロックされる場合は、タイムアウトの理由を伝えること。"""
    bridge = FakeBridge(mailbox, responder=lambda lua, undo: {"ok": 1})
    bridge.start()

    def always_blocked(self: Path):
        if self.suffix == ".res":
            raise PermissionError(13, "Permission denied")
        return Path.read_text(self).encode()

    monkeypatch.setattr(Path, "read_bytes", always_blocked)
    try:
        with pytest.raises(BridgeTimeout, match="ウイルス対策"):
            FileboxTransport(mailbox, timeout=0.2).call("return 1")
    finally:
        bridge.stop()
