"""保存したトラックテンプレート（``.RTrackTemplate``）の読み取り。

**REAPER を呼ばない純粋な処理だけを置く。** 読み込みは ``ops/template.py`` がやる。

中身はトラックのステートチャンクを並べたもの。開く前にここで中身を調べるのは、
**無いプラグインや無い音声ファイルがあると、REAPER がダイアログを出して止まる**ため
（REAPER 7.80 で実測: "Project Load Warning" / "Replace missing file..."）。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .fxchain import _fx_name, _tokens, _walk, short_fx_name

__all__ = [
    "TEMPLATES_DIRNAME",
    "TemplateInfo",
    "TemplateFx",
    "list_templates",
    "resolve_template",
    "missing_fx",
    "missing_media",
]

TEMPLATES_DIRNAME = "TrackTemplates"
TEMPLATE_EXT = ".rtracktemplate"


@dataclass(frozen=True)
class TemplateFx:
    name: str  # "VST: ReaEQ (Cockos)" / "JS: loser/3BandEQ"
    kind: str  # "VST" / "JS" / "CLAP" …
    ident: str  # "reaeq.dll" / "loser/3BandEQ" / "com.x.y"


@dataclass(frozen=True)
class TemplateInfo:
    name: str  # "drums/kit"
    path: Path
    tracks: tuple[str, ...] = ()
    fx: tuple[TemplateFx, ...] = ()
    media: tuple[str, ...] = ()

    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "tracks": list(self.tracks)}
        if self.fx:
            out["fx"] = list(dict.fromkeys(short_fx_name(f.name) for f in self.fx))
        return out


def _parse(text: str) -> tuple[tuple[str, ...], tuple[TemplateFx, ...], tuple[str, ...]]:
    tracks: list[str] = []
    fx: list[TemplateFx] = []
    media: list[str] = []
    for line, depth in _walk(text.splitlines()):
        s = line.strip()
        if depth == 0 and s.startswith("<TRACK"):
            tracks.append("")
        elif depth == 1 and tracks and s.startswith("NAME "):
            toks = _tokens(s)
            tracks[-1] = toks[1] if len(toks) > 1 else ""
        elif s.startswith("FILE "):
            toks = _tokens(s)
            if len(toks) > 1 and toks[1]:
                media.append(toks[1])
        elif s.startswith("<"):
            toks = _tokens(s)
            name = _fx_name(toks)
            kind = toks[0][1:]
            # Container と Video processor は REAPER に組み込み
            if name is None or kind in ("CONTAINER", "VIDEO_EFFECT"):
                continue
            at = 1 if kind == "JS" else 2
            fx.append(TemplateFx(name, kind, toks[at] if len(toks) > at else ""))
    return tuple(tracks), tuple(fx), tuple(dict.fromkeys(media))


_cache: dict[Path, tuple[tuple[float, int], tuple[Any, ...]]] = {}


def list_templates(resource_dir: Path) -> list[TemplateInfo]:
    """``TrackTemplates/`` 以下を全部（サブフォルダも）。名前順。"""
    root = resource_dir / TEMPLATES_DIRNAME
    if not root.is_dir():
        return []
    out = []
    for path in root.rglob("*"):
        if path.suffix.lower() != TEMPLATE_EXT or not path.is_file():
            continue
        try:
            st = path.stat()
            stamp = (st.st_mtime, st.st_size)
            cached = _cache.get(path)
            if cached is None or cached[0] != stamp:
                cached = (stamp, _parse(path.read_text(encoding="utf-8", errors="replace")))
                _cache[path] = cached
        except OSError:
            continue
        name = path.relative_to(root).with_suffix("").as_posix()
        out.append(TemplateInfo(name, path, *cached[1]))
    out.sort(key=lambda t: t.name.casefold())
    return out


def resolve_template(templates: list[TemplateInfo], name: Any) -> TemplateInfo:
    """名前 → テンプレート。相対名の完全一致 > ファイル名だけの完全一致（1 つのとき）。"""
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f'template は名前で指定してください（例 "drums"）: {name!r}')
    want = name.strip().replace("\\", "/").casefold()
    if want.endswith(TEMPLATE_EXT):
        want = want[: -len(TEMPLATE_EXT)]
    hits = [t for t in templates if t.name.casefold() == want] or [
        t for t in templates if t.name.rsplit("/", 1)[-1].casefold() == want
    ]
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise ValueError(
            f"'{name}' という名前のテンプレートが複数のフォルダにあります -> "
            + " / ".join(t.name for t in hits)
            + "。フォルダ付きの名前で指定してください"
        )
    if not templates:
        raise ValueError(
            f"テンプレート '{name}' はありません。保存済みのトラックテンプレートは 1 つもありません"
            "（REAPER でトラックを右クリックして保存できます）"
        )
    near = [t.name for t in templates if want in t.name.casefold()]
    shown = near or [t.name for t in templates]
    more = f" ほか {len(shown) - 20} 件" if len(shown) > 20 else ""
    raise ValueError(
        f"テンプレート '{name}' はありません。{'候補' if near else '保存済み'}: "
        + " / ".join(shown[:20])
        + more
    )


def _file_key(path: str) -> str:
    """``C:\\x\\Pro-Q 3.vst3<123`` → ``pro_q_3.vst3``。REAPER は記号を ``_`` に直して持つことがある。"""
    base = re.split(r"[\\/]", path.split("<", 1)[0])[-1]
    return re.sub(r"[^0-9a-z.]+", "_", base.casefold())


def missing_fx(info: TemplateInfo, installed: Iterable[tuple[str, str]]) -> list[str]:
    """入っていないプラグインの名前。``installed`` は ``(名前, ident)``。

    表示名はユーザーが変えられるので、ファイル名（JS / CLAP は ident）でも照合する。
    """
    names: set[str] = set()
    idents: set[str] = set()
    files: set[str] = set()
    for name, ident in installed:
        names.add(name.casefold())
        idents.add(ident.replace("\\", "/").casefold())
        files.add(_file_key(ident))
    out = []
    for f in info.fx:
        ident = f.ident.replace("\\", "/").casefold()
        if f.name.casefold() in names or (ident and ident in idents):
            continue
        if f.kind != "JS" and f.ident and _file_key(f.ident) in files:
            continue
        out.append(f.name)
    return list(dict.fromkeys(out))


def missing_media(info: TemplateInfo, bases: Iterable[Path]) -> list[str]:
    """見つからない音声ファイル。相対パスは ``bases`` のどこかにあればよい。"""
    folders = list(bases)
    return [
        m
        for m in info.media
        if not (Path(m).is_file() or any((base / m).is_file() for base in folders))
    ]
