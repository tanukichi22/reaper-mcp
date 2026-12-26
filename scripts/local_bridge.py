"""Windows folder-local REAPER startup helper（``scripts/local_bridge.py``）。

このプロジェクトを「フォルダ完結」で使うとき、REAPER 起動のたびにブリッジを
自動で立ち上げる。インストーラ（install.ps1 など）から専用の .venv で呼ばれる前提:

    .venv\\Scripts\\python.exe scripts\\local_bridge.py enable <resource-dir>
    .venv\\Scripts\\python.exe scripts\\local_bridge.py disable

これを ``reaper-mcp install-bridge --autostart`` とは使い分ける。こちらは:

- REAPER の Scripts にブリッジを**コピーしない**。リポジトリ内の
  ``bridge/reaper_mcp_bridge.lua`` を**絶対パス**で ``__startup.lua`` から参照する。
  だからこのフォルダ（リポジトリ）を消すと、以後の起動は ``reaper.file_exists``
  のガードで静かに何もしなくなる。
- 印で挟んだ**このヘルパー専用の塊**だけを ``Scripts/__startup.lua`` に書き足す。
  既存の中身・改行・BOM は一切変えない。消すときもその塊だけを消す。
- ``reaper-mcp install-bridge --autostart`` が作った塊（``core/autostart`` が管理する印）
  があれば、二重起動を避けるため ``enable`` で**こちらの塊に置き換える**。
  コマンドの ``disable`` は両方の塊を消す。``Scripts`` にコピー済みのブリッジは
  アクションに登録されていることがあるので消さず、場所だけ知らせる。

resource-dir は ``.runtime/local-bridge-resource-dir`` という 1 行テキストで
このリポジトリ直下に覚える。``disable`` は引数を取らず、その記録を元に消す。
何度実行しても安全（冪等）。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import List, Tuple

__all__ = [
    "STARTUP_FILENAME",
    "MARK_BEGIN",
    "MARK_END",
    "RECORD_NAME",
    "record_path",
    "repo_root",
    "bridge_path",
    "read_recorded_resource_dir",
    "write_recorded_resource_dir",
    "block_for",
    "read_startup",
    "write_startup",
    "find_this_block",
    "enable",
    "disable",
    "disable_command_autostart",
]

STARTUP_FILENAME = "__startup.lua"
MARK_BEGIN = "-- >>> reaper-mcp folder-local autostart (scripts/local_bridge.py が管理)"
MARK_END = "-- <<< reaper-mcp folder-local autostart"
RECORD_NAME = "local-bridge-resource-dir"


def record_path() -> Path:
    """resource-dir の記録を置く場所（リポジトリ直下 ``.runtime``）。"""
    return repo_root() / ".runtime" / RECORD_NAME


def repo_root() -> Path:
    """このファイル自身の位置からリポジトリ直下を割り出す。run 元に依存しない。"""
    return Path(__file__).resolve().parent.parent


def bridge_path() -> Path:
    """repo 内のブリッジへの絶対パス（存在しなくても返す）。"""
    return repo_root() / "bridge" / "reaper_mcp_bridge.lua"


def read_recorded_resource_dir() -> str | None:
    p = record_path()
    if not p.is_file():
        return None
    try:
        raw = p.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("#") and line:
            return line
    return None


def write_recorded_resource_dir(resource_dir: str) -> None:
    p = record_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    # 改行・エンコーディングに依存しないよう、この記録ファイルは常に自前で生成する
    # （ユーザーのファイルではない）。将来の自分向けの説明コメントも添える。
    p.write_text(
        f"# reaper-mcp ローカル自動起動用 resource-dir 記録（scripts/local_bridge.py が管理）\n"
        f"{resource_dir}\n",
        encoding="utf-8",
    )


def block_for(bridge: str) -> List[str]:
    """この専用ブロック（4 行）を組み立てる。bridge は repo ブリッジへの絶対パス。"""
    escaped = bridge.replace("\\", '\\\\').replace('"', '\\"')
    return [
        MARK_BEGIN,
        f'local __rmcp_bridge = "{escaped}"',
        "if reaper.file_exists(__rmcp_bridge) then dofile(__rmcp_bridge) end",
        MARK_END,
    ]


def read_startup(path: Path) -> Tuple[str, str, bool] | None:
    """(本文, 改行, BOM有無) を返す。無ければ None。読めなければ例外をそのまま。

    REAPER の ``__startup.lua`` は既定の cp932 など UTF-8 以外のバイトを含みうる。
    ``surrogateescape`` デコードで元のバイトを失わず、書き戻しで完全復元できるようにする。
    UTF-16 / NUL バイトを含むバイナリは触らず明確な ``UnicodeDecodeError`` を投げる。
    """
    if not path.is_file():
        return None
    raw = path.read_bytes()
    if b"\x00" in raw:
        raise UnicodeDecodeError("utf-8", raw, 0, 1, "バイナリ（NUL バイトを含む）です")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise UnicodeDecodeError("utf-8", raw, 0, len(raw), "UTF-16 のバイナリは扱いません")
    bom = raw.startswith(b"\xef\xbb\xbf")
    data = raw[3:] if bom else raw
    text = data.decode("utf-8", errors="surrogateescape")
    newline = "\r\n" if "\r\n" in text else "\n"
    return text, newline, bom


def write_startup(path: Path, text: str, bom: bool) -> None:
    data = text.encode("utf-8", errors="surrogateescape")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((b"\xef\xbb\xbf" if bom else b"") + data)


def find_this_block(text: str, newline: str) -> tuple[int, int] | None:
    """別フォルダの設定やユーザー編集済みの箇所は消さない。"""
    block = newline.join(block_for(str(bridge_path()))) + newline
    start = text.find(block)
    if start < 0 or (start and text[start - 1] != "\n"):
        return None
    return start, start + len(block)


def _load_core():
    """同じフォルダの ``reaper_mcp.core`` を読む（どの Python から呼ばれてもこの版を使う）。"""
    src = str(repo_root() / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from reaper_mcp.core import autostart, paths

    return autostart, paths


def _strip_command_block(text: str, newline: str) -> str:
    """``install-bridge --autostart`` の塊を除く。壊れていて除けなければ中止する。"""
    autostart, _ = _load_core()
    result = autostart.remove_block(text, newline)
    if autostart.BEGIN in result:
        raise OSError(
            "install-bridge の自動起動設定が編集されています。"
            f"{STARTUP_FILENAME} の「{autostart.BEGIN}」以降を手で消してください。"
        )
    return result


def enable(resource_dir: str) -> str:
    """``"created"`` / ``"added"`` / ``"already"`` / ``"migrated"`` を返す。"""
    resource = Path(resource_dir).resolve()
    startup = resource / "Scripts" / STARTUP_FILENAME
    read = read_startup(startup)
    text, newline, bom = read or ("", "\n", False)
    original = text
    text = _strip_command_block(text, newline)
    migrated = text != original
    if find_this_block(text, newline):
        if read_recorded_resource_dir() != str(resource):
            write_recorded_resource_dir(str(resource))
        if migrated:
            write_startup(startup, text, bom)
            return "migrated"
        return "already"
    if MARK_BEGIN in text or MARK_END in text:
        raise OSError("別フォルダの起動設定または編集済みの設定があります。先に元のフォルダで uninstall.bat を実行してください。")

    # 元の改行を含めて復元するため、追加した区切りの有無を記録する。
    sep = newline if text and not text.endswith("\n") else ""
    record = record_path()
    write_recorded_resource_dir(str(resource))
    with record.open("a", encoding="utf-8") as f:
        if sep:
            f.write("# separator\n")
        if read is None:
            f.write("# created\n")
    block = newline.join(block_for(str(bridge_path()))) + newline
    write_startup(startup, text + sep + block, bom)
    if migrated:
        return "migrated"
    return "created" if read is None else "added"


def disable() -> str:
    resource = read_recorded_resource_dir()
    if not resource:
        return "absent"
    startup = Path(resource) / "Scripts" / STARTUP_FILENAME
    read = read_startup(startup)
    if not read:
        return "absent"
    text, newline, bom = read
    span = find_this_block(text, newline)
    if span is None:
        if MARK_BEGIN in text:
            raise OSError("自動起動設定が変更されています。他の設定を保護するため削除を中止しました。")
        return "absent"
    start, end = span
    flags = record_path().read_text("utf-8").splitlines()
    if "# separator" in flags and text[:start].endswith(newline):
        start -= len(newline)
    result = text[:start] + text[end:]
    if "# created" in flags and not result and not bom:
        startup.unlink()
    else:
        write_startup(startup, result, bom)
    return "removed"


def disable_command_autostart() -> List[Path]:
    """``install-bridge --autostart`` の塊を消し、消した ``Scripts`` の一覧を返す。

    コマンド方式は resource-dir を記録しないので、記録と標準の場所の両方を見る。
    """
    _, paths = _load_core()
    recorded = read_recorded_resource_dir()
    candidates = ([Path(recorded)] if recorded else []) + paths.reaper_resource_dirs()
    removed: List[Path] = []
    for resource in dict.fromkeys(candidates):
        scripts = resource / "Scripts"
        read = read_startup(scripts / STARTUP_FILENAME)
        if not read:
            continue
        text, newline, bom = read
        result = _strip_command_block(text, newline)
        if result != text:
            write_startup(scripts / STARTUP_FILENAME, result, bom)
            removed.append(scripts)
    return removed


def _print_copied_bridge(scripts: Path) -> None:
    copied = scripts / bridge_path().name
    if copied.is_file():
        print(f"コピー済みのブリッジは残しています（不要なら手で消してください）: {copied}")


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1].lower() in ("-h", "--help"):
        print(
            "使い方:\n"
            "  .venv\\Scripts\\python.exe scripts\\local_bridge.py enable <resource-dir>\n"
            "  .venv\\Scripts\\python.exe scripts\\local_bridge.py disable\n"
            "\n"
            "enable は resource-dir（REAPER リソースフォルダ）を .runtime に記録し、\n"
            "Scripts/__startup.lua にこのヘルパー専用のブロックだけを書き足す。\n"
            "install-bridge --autostart の設定があれば、このブロックに置き換える。\n"
            "disable はどちらの方式の自動起動も消す。何度実行しても安全。",
            file=sys.stderr,
        )
        return 2

    cmd = argv[1].lower()
    try:
        if cmd == "enable":
            if len(argv) < 3:
                print("error: enable には resource-dir 引数が必要です", file=sys.stderr)
                return 2
            status = enable(argv[2])
            if status == "migrated":
                print(
                    "install-bridge --autostart の設定を、"
                    "このフォルダ専用の起動ブロックに置き換えました。"
                )
                _print_copied_bridge(Path(argv[2]).resolve() / "Scripts")
            elif status == "already":
                print("このフォルダ専用のブロックは既に有効です。")
            else:
                print("このフォルダ専用の起動ブロックを書き足しました。")
            return 0
        if cmd == "disable":
            status = disable()
            if status == "removed":
                print("このフォルダ専用の起動ブロックを消しました。")
            command_removed = disable_command_autostart()
            for scripts in command_removed:
                print(f"install-bridge --autostart の設定を消しました: {scripts / STARTUP_FILENAME}")
                _print_copied_bridge(scripts)
            if status == "absent" and not command_removed:
                print("自動起動の設定は見つかりません（既に無いか未設定）。")
            return 0
    except (OSError, UnicodeDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"error: 不明なサブコマンド '{argv[1]}'", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
