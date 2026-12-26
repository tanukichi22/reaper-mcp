"""利用者が書く設定メモ（``<REAPER リソース>/reaper-mcp/notes/*.md``）。

**目次だけを説明文に載せ、本文は ``read_notes`` で必要なときに読む。**
説明文は毎回の会話に入るので、本文まで載せると使わない作業でもトークンを払う。

「いつ読むか」は各メモの ``description``（先頭の front matter）に**利用者が書く**。
MCP 側は使い方の規範を持たず、書かれたものを届けるだけ。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "NOTES_DIRNAME",
    "NOTE_EXT",
    "Note",
    "list_notes",
    "read_note",
    "index_text",
]

NOTES_DIRNAME = "notes"
NOTE_EXT = ".md"
#: 目次の 1 行の長さ。説明文に毎回入るので短く切る
DESCRIPTION_LIMIT = 160
#: 目次に載せる件数
INDEX_LIMIT = 30
#: 本文を返す上限（文字数）。これを超えたら切って truncated を立てる
CONTENT_LIMIT = 20_000


@dataclass(frozen=True)
class Note:
    name: str
    path: Path
    description: str


def _split_front_matter(text: str) -> tuple[dict[str, str], str]:
    """``---`` で囲まれた先頭部分の ``key: value`` と、残りの本文。"""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    for end in range(1, len(lines)):
        if lines[end].strip() == "---":
            meta: dict[str, str] = {}
            for line in lines[1:end]:
                key, sep, value = line.partition(":")
                if sep and key.strip():
                    meta[key.strip().lower()] = value.strip().strip("\"'")
            return meta, "\n".join(lines[end + 1 :]).lstrip("\n")
    return {}, text


def _describe(text: str) -> str:
    """``description`` が無ければ、本文の最初の空でない行（見出しの # は外す）。"""
    meta, body = _split_front_matter(text)
    desc = meta.get("description", "")
    if not desc:
        for line in body.splitlines():
            line = line.strip().lstrip("#").strip()
            if line:
                desc = line
                break
    desc = " ".join(desc.split())
    if len(desc) > DESCRIPTION_LIMIT:
        desc = desc[: DESCRIPTION_LIMIT - 1] + "…"
    return desc


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig", errors="replace")


def list_notes(personal_dir: Path | None) -> list[Note]:
    """``notes/`` 直下の ``.md``。名前順。フォルダが無ければ空。"""
    if personal_dir is None:
        return []
    root = personal_dir / NOTES_DIRNAME
    if not root.is_dir():
        return []
    out = []
    for path in root.iterdir():
        if not path.is_file() or path.suffix.lower() != NOTE_EXT:
            continue
        try:
            desc = _describe(_read(path))
        except OSError:
            continue
        out.append(Note(name=path.stem, path=path, description=desc))
    out.sort(key=lambda n: n.name.casefold())
    return out


def read_note(personal_dir: Path | None, name: str) -> dict[str, Any]:
    """メモの本文。名前は大文字小文字を問わず、``.md`` は付けても付けなくてもよい。"""
    if not isinstance(name, str) or not name.strip():
        raise ValueError('メモの名前を指定してください（例 "mix"）。引数なしで呼ぶと一覧が返ります')
    want = name.strip()
    if want.lower().endswith(NOTE_EXT):
        want = want[: -len(NOTE_EXT)]
    notes = list_notes(personal_dir)
    hit = next((n for n in notes if n.name.casefold() == want.casefold()), None)
    if hit is None:
        if not notes:
            raise ValueError(f"メモ '{name}' はありません。メモは 1 つもありません")
        near = [n.name for n in notes if want.casefold() in n.name.casefold()]
        shown = near or [n.name for n in notes]
        label = "候補" if near else "あるメモ"
        raise ValueError(f"メモ '{name}' はありません。{label}: " + " / ".join(shown))

    _meta, body = _split_front_matter(_read(hit.path))
    out: dict[str, Any] = {
        "name": hit.name,
        "description": hit.description,
        "file": str(hit.path),
        "content": body[:CONTENT_LIMIT],
    }
    if len(body) > CONTENT_LIMIT:
        out["truncated"] = True
        out["chars"] = len(body)
    return out


def index_text(notes: list[Note]) -> str | None:
    """説明文に載せる目次。メモが無ければ None（段落ごと出さない）。"""
    if not notes:
        return None
    lines = [
        "- ユーザーが書いた設定メモがあります。本文は read_notes(name) で読めます。",
        "  次の説明（いつ読むか）もユーザーが書いたものです:",
    ]
    for note in notes[:INDEX_LIMIT]:
        lines.append(f"  - {note.name}: {note.description}" if note.description else f"  - {note.name}")
    if len(notes) > INDEX_LIMIT:
        lines.append(f"  - ほか {len(notes) - INDEX_LIMIT} 件（read_notes() で一覧）")
    return "\n".join(lines) + "\n"
