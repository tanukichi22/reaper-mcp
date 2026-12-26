"""REAPER の起動時にブリッジを動かす。

``<リソース>/Scripts/__startup.lua`` は REAPER が起動のたびに実行する。そこへ
**印で挟んだ塊だけ**を書き足し、消すときもその塊だけを消す。利用者が書いた中身には触らない。

ブリッジは新しいインスタンスが起動すると古いほうが静かに止まる作り
（``reaper_mcp_bridge.lua`` の ``instance``）なので、自動で起動した後にアクションから
実行しても二重には動かない（実行し直しになる）。
"""

from __future__ import annotations

from pathlib import Path

__all__ = [
    "STARTUP_FILENAME",
    "BEGIN",
    "END",
    "block",
    "is_enabled",
    "enable",
    "disable",
    "remove_block",
]

STARTUP_FILENAME = "__startup.lua"
BEGIN = "-- >>> reaper-mcp autostart (reaper-mcp install-bridge が管理。手で消してもよい)"
END = "-- <<< reaper-mcp autostart"


def block(bridge_filename: str) -> list[str]:
    return [
        BEGIN,
        f'dofile(reaper.GetResourcePath() .. "/Scripts/{bridge_filename}")',
        END,
    ]


def _read(path: Path) -> tuple[str, str, bool]:
    """(本文, 改行, BOM の有無)。改行と BOM は書き戻すときに保つ。

    REAPER の ``__startup.lua`` は既定の cp932 など UTF-8 以外のバイトを含みうる。
    ``surrogateescape`` で元のバイトをロスなく保ち、書き戻しで完全復元できるようにする。
    """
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


def _write(path: Path, text: str, bom: bool) -> None:
    data = text.encode("utf-8", errors="surrogateescape")
    path.write_bytes((b"\xef\xbb\xbf" if bom else b"") + data)


def _has_block(text: str) -> bool:
    lines = [line.strip() for line in text.splitlines()]
    return BEGIN in lines and END in lines


def is_enabled(scripts_dir: Path) -> bool:
    path = scripts_dir / STARTUP_FILENAME
    if not path.is_file():
        return False
    try:
        text, _, _ = _read(path)
    except (OSError, UnicodeDecodeError):
        return False
    return _has_block(text)


def enable(scripts_dir: Path, bridge_filename: str) -> str:
    """塊を書き足す。``"added"`` / ``"created"`` / ``"already"`` を返す。"""
    path = scripts_dir / STARTUP_FILENAME
    if not path.exists():
        scripts_dir.mkdir(parents=True, exist_ok=True)
        _write(path, "\n".join(block(bridge_filename)) + "\n", False)
        return "created"
    text, newline, bom = _read(path)
    if _has_block(text):
        return "already"
    sep = "" if text == "" or text.endswith(("\n", "\r\n")) else newline
    blank = newline if text.strip() else ""
    _write(path, text + sep + blank + newline.join(block(bridge_filename)) + newline, bom)
    return "added"


def disable(scripts_dir: Path) -> str:
    """塊だけを消す。``"removed"`` / ``"absent"`` を返す。ファイル自体は消さない。"""
    path = scripts_dir / STARTUP_FILENAME
    if not path.is_file():
        return "absent"
    text, newline, bom = _read(path)
    result = remove_block(text, newline)
    if result == text:
        return "absent"
    _write(path, result, bom)
    return "removed"


def remove_block(text: str, newline: str) -> str:
    """塊を除いた本文を返す。塊が無い・閉じていないときは元のまま返す。"""
    if not _has_block(text):
        return text
    lines = text.split(newline)
    out: list[str] = []
    inside = False
    for line in lines:
        if line.strip() == BEGIN:
            inside = True
            # 書き足すときに入れた空行も一緒に消す
            if out and out[-1].strip() == "":
                out.pop()
            continue
        if inside:
            if line.strip() == END:
                inside = False
            continue
        out.append(line)
    if inside:  # 終わりの印が無い。後ろの利用者の行まで消さない
        return text
    result = newline.join(out)
    if result and not result.endswith(newline) and text.endswith(newline):
        result += newline
    return result
