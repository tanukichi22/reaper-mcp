"""ファイルを一瞬つかまれても、要求と応答を落とさない・二度実行しない。

Windows ではウイルス対策やインデクサが、作られたばかりのファイルを開くことがある。
その間は読めない・消せない・置き換えられない。本物の共有違反を起こして確かめる。
"""

from __future__ import annotations

import contextlib
import json
import sys

import pytest

pytest.importorskip("lupa", reason="lupa（組み込み Lua）が必要")
if sys.platform != "win32":
    pytest.skip("Windows の共有違反を使う", allow_module_level=True)

import ctypes  # noqa: E402
from ctypes import wintypes  # noqa: E402

from tests.test_bridge_lua import Bridge  # noqa: E402

SHARE_READ, SHARE_DELETE = 1, 4
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateFileW.restype = wintypes.HANDLE
_k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                             wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
_k32.CloseHandle.argtypes = [wintypes.HANDLE]


@contextlib.contextmanager
def held(path, share: int):
    """``path`` を開いたままにする。``share`` で許したこと以外は、ほかから失敗する。"""
    handle = _k32.CreateFileW(str(path), 0x80000000, share, None, 3, 0, None)
    assert handle != wintypes.HANDLE(-1).value, ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        _k32.CloseHandle(handle)


@pytest.fixture
def bridge(tmp_path) -> Bridge:
    return Bridge(tmp_path)


def send(bridge: Bridge, request_id: str = "r1"):
    path = bridge.req_dir / f"{request_id}.req"
    path.write_bytes(f"{request_id}\n\nreaper.ShowConsoleMsg('ran') return {{ ok = true }}".encode())
    return path


def tick(bridge: Bridge) -> None:
    bridge.mod.process()


def runs(bridge: Bridge) -> int:
    return list(bridge.fake.state.console.values()).count("ran")


def answer(bridge: Bridge, request_id: str = "r1"):
    path = bridge.res_dir / f"{request_id}.res"
    return json.loads(path.read_text(encoding="utf-8"))["result"] if path.is_file() else None


def test_unreadable_request_is_read_later(bridge: Bridge):
    path = send(bridge)
    with held(path, SHARE_DELETE):  # 読めないが、消すことはできる
        tick(bridge)
        assert path.exists() and runs(bridge) == 0
    tick(bridge)
    assert answer(bridge) == {"ok": True} and runs(bridge) == 1 and not path.exists()


def test_undeletable_request_runs_only_once(bridge: Bridge):
    path = send(bridge)
    with held(path, SHARE_READ):  # 読めるが、消せない
        tick(bridge)
        tick(bridge)
        assert answer(bridge) == {"ok": True} and runs(bridge) == 1
    tick(bridge)
    assert runs(bridge) == 1 and not path.exists()


def test_blocked_response_is_written_later(bridge: Bridge):
    send(bridge)
    blocked = bridge.res_dir / "r1.res.part"
    blocked.write_bytes(b"")
    with held(blocked, 0):
        tick(bridge)
        assert answer(bridge) is None and runs(bridge) == 1
    tick(bridge)
    assert answer(bridge) == {"ok": True} and runs(bridge) == 1


def test_a_blocked_request_does_not_hold_up_the_others(bridge: Bridge):
    path = send(bridge)
    with held(path, SHARE_DELETE):
        send(bridge, "r2")
        tick(bridge)
        assert answer(bridge, "r2") == {"ok": True}


def test_gives_up_on_a_response_nobody_can_receive(bridge: Bridge):
    send(bridge)
    blocked = bridge.res_dir / "r1.res.part"
    blocked.write_bytes(b"")
    with held(blocked, 0):
        tick(bridge)
        bridge.fake.state.clock_offset = 120.0
        tick(bridge)
    tick(bridge)
    assert answer(bridge) is None
