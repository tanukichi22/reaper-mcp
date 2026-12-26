"""mailbox の場所の解決。

既存 OSS の Windows 対応が弱い最大の原因がここなので、設定ゼロで当たることを目標にする。

解決順序:
  1. 環境変数 ``REAPER_MCP_MAILBOX``
  2. ビーコンファイル（bridge.lua が起動時に書く。ポータブル版でも当たる）
  3. 標準リソースパスからの推測
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "MailboxLocation",
    "find_mailbox",
    "user_config_dir",
    "user_cache_dir",
    "reaper_resource_dirs",
    "PERSONAL_DIRNAME",
    "personal_dir",
]

MAILBOX_DIRNAME = "reaper_mcp_mailbox"
BEACON_FILENAME = "mailbox.txt"
ENV_MAILBOX = "REAPER_MCP_MAILBOX"


@dataclass(frozen=True)
class MailboxLocation:
    path: Path
    source: str  # "env" | "beacon" | "guess"
    exists: bool

    def describe(self) -> str:
        label = {
            "env": f"環境変数 {ENV_MAILBOX}",
            "beacon": "ビーコンファイル（bridge.lua が記録）",
            "guess": "標準リソースパスからの推測",
        }[self.source]
        state = "存在する" if self.exists else "未作成（ブリッジ未起動の可能性）"
        return f"{self.path}  [{label} / {state}]"


def user_config_dir() -> Path:
    """bridge.lua の user_config_dir() と同じ場所を返す。"""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA")
        if base:
            return Path(base) / "reaper-mcp"
        return Path.home() / "AppData" / "Roaming" / "reaper-mcp"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "reaper-mcp"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    return (Path(xdg) if xdg else Path.home() / ".config") / "reaper-mcp"


def user_cache_dir() -> Path:
    """採譜のキャッシュとモデルの置き場所。"""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        if base:
            return Path(base) / "reaper-mcp"
        return Path.home() / "AppData" / "Local" / "reaper-mcp"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "reaper-mcp"
    xdg = os.environ.get("XDG_CACHE_HOME")
    return (Path(xdg) if xdg else Path.home() / ".cache") / "reaper-mcp"


def reaper_resource_dirs() -> list[Path]:
    """REAPER のリソースディレクトリ候補（存在するものだけ）。"""
    candidates: list[Path] = []
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            candidates.append(Path(appdata) / "REAPER")
        for prog in ("ProgramFiles", "ProgramFiles(x86)"):
            base = os.environ.get(prog)
            if base:
                candidates.append(Path(base) / "REAPER")
    elif sys.platform == "darwin":
        candidates.append(Path.home() / "Library" / "Application Support" / "REAPER")
    else:
        candidates.append(Path.home() / ".config" / "REAPER")
    return [p for p in candidates if p.is_dir()]


#: 利用者ごとの設定の置き場所。REAPER のリソースフォルダの下
PERSONAL_DIRNAME = "reaper-mcp"


def personal_dir(mailbox: str | os.PathLike[str] | None = None) -> Path | None:
    """利用者ごとの設定フォルダ（``<REAPER リソース>/reaper-mcp``）。存在しなくても返す。

    **REAPER に問い合わせずに決める**（サーバ起動時、説明文を組み立てる時点で要るため）。
    bridge.lua は mailbox を必ず ``GetResourcePath()`` 直下に作るので、
    mailbox の親がリソースフォルダになる。ポータブル版でもビーコン経由で当たる。
    mailbox を環境変数で別の場所に移しているときだけ、標準の場所から推測する。
    """
    location = find_mailbox(mailbox)
    if location.path.name == MAILBOX_DIRNAME and location.path.parent.is_dir():
        return location.path.parent / PERSONAL_DIRNAME
    resources = reaper_resource_dirs()
    return resources[0] / PERSONAL_DIRNAME if resources else None


def _read_beacon() -> Path | None:
    beacon = user_config_dir() / BEACON_FILENAME
    try:
        raw = beacon.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return Path(raw) if raw else None


def find_mailbox(override: str | os.PathLike[str] | None = None) -> MailboxLocation:
    if override:
        p = Path(override)
        return MailboxLocation(p, "env", p.is_dir())

    env = os.environ.get(ENV_MAILBOX)
    if env:
        p = Path(env)
        return MailboxLocation(p, "env", p.is_dir())

    beacon = _read_beacon()
    if beacon is not None:
        return MailboxLocation(beacon, "beacon", beacon.is_dir())

    for resource in reaper_resource_dirs():
        p = resource / MAILBOX_DIRNAME
        if p.is_dir():
            return MailboxLocation(p, "guess", True)

    resources = reaper_resource_dirs()
    fallback = (resources[0] if resources else user_config_dir()) / MAILBOX_DIRNAME
    return MailboxLocation(fallback, "guess", False)
