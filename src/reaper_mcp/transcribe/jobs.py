"""サーバ側の採譜ジョブ。torch は import しない。"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .cache import (
    cache_root,
    file_hash,
    job_dir,
    read_json,
    write_json,
)
from .notes import compact_notes
from .timegrid import grid_from_dict, parse_bars

__all__ = [
    "ENV_WORKER",
    "HINT_RUNNING",
    "analyze_song",
    "get_part",
    "resolve_audio",
]

ENV_WORKER = "REAPER_MCP_TRANSCRIBE_WORKER"
HINT_RUNNING = (
    "同じ file で analyze_song をもう一度呼んでください。"
    "GPU なら数十秒、CPU だけなら数分かかることがあります。"
)
_LOCK = "worker.lock"
CREATE_NO_WINDOW = 0x08000000


def resolve_audio(file: str) -> Path:
    text = str(file).strip().strip('"')
    if not text:
        raise ValueError('file を指定してください（例: "D:/ref/song.mp3"）')
    path = Path(text)
    if not path.is_absolute():
        path = Path.cwd() / path
    if not path.is_file():
        raise ValueError(
            f"ファイルがありません: {path}。"
            "絶対パスか、今の作業フォルダからの相対パスで指定してください"
        )
    return path.resolve()


def analyze_song(file: str) -> dict[str, Any]:
    path = resolve_audio(file)
    job_id = file_hash(path)
    job = job_dir(job_id)
    job.mkdir(parents=True, exist_ok=True)
    write_json(job / "source.json", {"file": str(path)})

    status = read_json(job / "status.json")
    if status and status.get("status") == "done" and (job / "summary.json").is_file():
        summary = read_json(job / "summary.json")
        if summary:
            summary["id"] = job_id
            summary["status"] = "done"
            return summary

    if status and status.get("status") == "error":
        reason = status.get("error") or "不明なエラー"
        if not status.get("reported"):
            status["reported"] = True
            write_json(job / "status.json", status)
            raise ValueError(
                f"採譜が失敗しました: {reason}。"
                "同じ file で analyze_song を呼び直してください"
            ) from None
        (job / "status.json").unlink(missing_ok=True)
        status = None

    running = _running_lock()
    if running:
        if running.get("id") == job_id and _pid_alive(int(running["pid"])):
            return _running_payload(job_id, path)
        if _pid_alive(int(running["pid"])):
            raise ValueError(
                "別の曲を採譜中です。終わってから同じ file で analyze_song を呼んでください"
            )
        _clear_lock()

    if status and status.get("status") == "running":
        pid_path = job / "pid"
        try:
            pid = int(pid_path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            pid = 0
        if pid and _pid_alive(pid):
            return _running_payload(job_id, path)
        # status を読んでから pid を見るまでの間に、終わっていることがある
        latest = read_json(job / "status.json")
        if latest and latest.get("status") != "running":
            return analyze_song(file)
        write_json(
            job / "status.json",
            {
                "status": "error",
                "error": "採譜のプロセスが途中で止まりました",
                "reported": True,
            },
        )
        _clear_lock()
        raise ValueError(
            "採譜のプロセスが途中で止まりました。"
            "同じ file で analyze_song を呼び直してください"
        )

    # 前回失敗した status を消して起動
    (job / "status.json").unlink(missing_ok=True)
    _spawn(job_id, path, job)
    return _running_payload(job_id, path)


def get_part(job_id: str, part: str, bars: str | None = None) -> dict[str, Any]:
    if part not in ("melody", "bass", "chords"):
        raise ValueError('part は "melody" / "bass" / "chords" のどれかです')
    job = job_dir(job_id.strip())
    status = read_json(job / "status.json")
    if not status:
        raise ValueError(
            f"id {job_id!r} の採譜結果がありません。"
            "先に analyze_song(file) を呼んでください"
        )
    if status.get("status") == "running":
        raise ValueError(
            "採譜がまだ終わっていません。同じ file で analyze_song をもう一度呼んで状態を確認してください"
        )
    if status.get("status") == "error":
        reason = status.get("error") or "不明なエラー"
        raise ValueError(
            f"採譜が失敗しました: {reason}。同じ file で analyze_song を呼び直してください"
        )
    result = read_json(job / "result.json")
    if not result:
        raise ValueError("採譜結果が壊れています。同じ file で analyze_song を呼び直してください")
    grid = grid_from_dict(result["grid"])
    start, end = parse_bars(bars, grid.n_bars)
    span = f"{start}-{end}"
    if part in ("melody", "bass"):
        notes = [n for n in result[part] if _note_in_range(n, start, end)]
        return {"part": part, "bars": span, "notes": compact_notes(notes, grid)}
    chords = [c for c in result["chords"] if start <= int(c["bar"]) <= end]
    return {
        "part": "chords",
        "bars": span,
        "chords": [{k: v for k, v in c.items() if k != "bar"} for c in chords],
    }


def _note_in_range(note: dict[str, Any], start: int, end: int) -> bool:
    raw = note.get("start")
    if not raw:
        return True
    try:
        bar = int(str(raw).split(".", 1)[0])
    except ValueError:
        return True
    return start <= bar <= end


def _running_payload(job_id: str, path: Path) -> dict[str, Any]:
    return {
        "id": job_id,
        "status": "running",
        "source": {"file": str(path)},
        "hint": HINT_RUNNING,
    }


def _worker_cmd() -> list[str]:
    override = os.environ.get(ENV_WORKER)
    if override:
        text = override.strip()
        if text.startswith("["):
            import json

            return [str(p) for p in json.loads(text)]
        import shlex

        return shlex.split(text, posix=(os.name != "nt"))
    return [sys.executable, "-m", "reaper_mcp.transcribe.worker"]


def _spawn(job_id: str, path: Path, job: Path) -> None:
    log = job / "worker.log"
    cmd = [*_worker_cmd(), "--job", str(job), "--file", str(path)]
    out = log.open("w", encoding="utf-8")
    kwargs: dict[str, Any] = {
        "args": cmd,
        "stdin": subprocess.DEVNULL,
        "stdout": out,
        "stderr": subprocess.STDOUT,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    # 起動より先に書く。後から書くと、すぐ終わった worker の "done" を "running" で上書きする
    write_json(job / "status.json", {"status": "running", "source": str(path)})
    try:
        proc = subprocess.Popen(**kwargs)
    except OSError:
        (job / "status.json").unlink(missing_ok=True)
        raise
    finally:
        out.close()
    (job / "pid").write_text(str(proc.pid), encoding="utf-8")
    write_json(cache_root() / _LOCK, {"id": job_id, "pid": proc.pid, "started": time.time()})


def _running_lock() -> dict[str, Any] | None:
    return read_json(cache_root() / _LOCK)


def _clear_lock() -> None:
    (cache_root() / _LOCK).unlink(missing_ok=True)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _pid_alive_windows(pid: int) -> bool:
    """Windows の ``os.kill(pid, 0)`` は存在確認ではなく、終わった pid でも成功する。"""
    import ctypes
    from ctypes import wintypes

    synchronize, wait_timeout, access_denied = 0x00100000, 0x102, 5
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.OpenProcess(synchronize, False, pid)
    if not handle:
        return ctypes.get_last_error() == access_denied
    try:
        return kernel32.WaitForSingleObject(handle, 0) == wait_timeout
    finally:
        kernel32.CloseHandle(handle)
