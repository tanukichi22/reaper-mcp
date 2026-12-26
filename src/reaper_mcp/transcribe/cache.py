"""採譜キャッシュ。標準ライブラリと ``core`` だけ。torch は import しない。"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from ..core.paths import user_cache_dir

__all__ = [
    "ENV_CACHE",
    "HASH_LEN",
    "cache_root",
    "models_dir",
    "file_hash",
    "job_dir",
    "read_json",
    "write_json",
    "clear_jobs",
]

ENV_CACHE = "REAPER_MCP_CACHE"
HASH_LEN = 12
_CHUNK = 1024 * 1024
#: サーバと worker が同じファイルを同時に触ると、Windows は一瞬だけアクセスを拒否する
_RETRIES = 40
_RETRY_WAIT = 0.025


def cache_root() -> Path:
    override = os.environ.get(ENV_CACHE)
    root = Path(override) if override else user_cache_dir() / "transcribe"
    root.mkdir(parents=True, exist_ok=True)
    return root


def models_dir() -> Path:
    path = cache_root() / "models"
    path.mkdir(parents=True, exist_ok=True)
    return path


def file_hash(path: Path) -> str:
    """ファイルの中身の SHA-256 の先頭。パスや更新日時は見ない。"""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()[:HASH_LEN]


def job_dir(job_id: str) -> Path:
    return cache_root() / "jobs" / job_id


def read_json(path: Path) -> dict[str, Any] | None:
    for attempt in range(_RETRIES):
        try:
            raw = path.read_text(encoding="utf-8")
            break
        except PermissionError:
            if attempt == _RETRIES - 1:
                return None
            time.sleep(_RETRY_WAIT)
        except OSError:
            return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    fd, tmp = tempfile.mkstemp(prefix=path.name, suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        for attempt in range(_RETRIES):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == _RETRIES - 1:
                    raise
                time.sleep(_RETRY_WAIT)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def clear_jobs() -> int:
    """分離した音声と結果を消す。モデルは残す。消したジョブ数を返す。"""
    root = cache_root() / "jobs"
    if not root.is_dir():
        return 0
    n = 0
    for child in list(root.iterdir()):
        if not child.is_dir():
            child.unlink(missing_ok=True)
            continue
        for item in child.rglob("*"):
            if item.is_file():
                item.unlink(missing_ok=True)
        for item in sorted(child.rglob("*"), reverse=True):
            if item.is_dir():
                item.rmdir()
        child.rmdir()
        n += 1
    lock = cache_root() / "worker.lock"
    lock.unlink(missing_ok=True)
    return n
