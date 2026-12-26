"""L1 ops: インストール済みプラグインの一覧と絞り込み。

トラックに刺さっている FX（``ops/fx.py``）ではなく、**この PC に入っている
プラグインの台帳**を扱う。名前は ``EnumInstalledFX`` から、分類は
``core/fxtags.py``（REAPER のリソースフォルダの ini）から取って突き合わせる。

絞り込みは Python 側でやる。分類がそもそも Python 側にしか無いのと、
Lua に条件を持ち込むと「REAPER 側で 1 往復ぶん複雑なことをする」割に
何も速くならないため（列挙自体が 1 回で終わる）。

**引数なしで呼べることが要**。「コンプを挿したい」と思った人間も LLM も、
最初は検索語を持っていない。引数なしのときはカテゴリ・ベンダー・
フォルダの**件数一覧（目次）**を返し、そこから絞らせる。
"""

from __future__ import annotations

from typing import Any

from pathlib import Path

from ..core import fxchain, tracktemplate
from ..core.fxtags import describe, load_tags
from ..core.luagen import build_chunk
from ..transport.base import Transport

__all__ = ["find_fx", "installed_fx"]

#: 目次に載せるベンダーの数。実機で 60 社以上あり、全部出すと目次が本文より長い。
VENDOR_MENU_LIMIT = 40
#: 目次に載せる保存済みチェーンの数
CHAIN_MENU_LIMIT = 50
#: 既定の返却件数。Dynamics は実機で 128 個あるので、全部返すと読む気が失せる。
DEFAULT_LIMIT = 60
MAX_LIMIT = 400

_ENUM = build_chunk(
    """
-- EnumInstalledFX は初回だけ ~230ms かかる（実測 798 個）。
-- 絞り込みは Python 側でやるので、ここでは素直に全部返す。
local out = arr({})
local i = 0
while i < 20000 do
  local ok, name, ident = _R.EnumInstalledFX(i)
  if not ok then break end
  out[#out + 1] = { name = name, ident = ident }
  i = i + 1
end
-- 内蔵の Video Processor は EnumInstalledFX に出てこない
out[#out + 1] = { name = "Video processor", ident = "__builtin_video_processor" }
-- 保存済みチェーンの置き場所も同じ往復で受け取る
return { fx = out, resource = _R.GetResourcePath() }
"""
)


def installed_fx(tr: Transport) -> list[dict[str, Any]]:
    """インストール済みプラグインを分類つきで返す（1 往復）。"""
    return _installed(tr)[0]


def installed_idents(tr: Transport) -> list[tuple[str, str]]:
    """インストール済みプラグインの ``(名前, ident)``。入っているかの照合に使う。"""
    rows = tr.call(_ENUM, timeout=30.0).get("fx") or []
    return [(r["name"], r["ident"]) for r in rows if r.get("name") and r.get("ident")]


def _installed(tr: Transport) -> tuple[list[dict[str, Any]], Path | None]:
    got = tr.call(_ENUM, timeout=30.0)
    rows = got.get("fx") or []
    resource = Path(got["resource"]) if got.get("resource") else None
    tags = load_tags()
    out = []
    for row in rows:
        name, ident = row.get("name"), row.get("ident")
        if not name or not ident:
            continue
        entry = describe(name, ident, tags)
        if ident == "__builtin_video_processor":
            entry.update(categories=["Video"], vendor="Cockos")
        out.append(entry)
    return out, resource


def _chain_rows(chains: list[fxchain.ChainInfo], query: str | None) -> list[dict[str, Any]]:
    """名前・メモ・中の FX 名で絞る（query が無ければ全部）。"""
    if not query:
        return [c.summary() for c in chains]
    q = query.casefold()
    out = []
    for c in chains:
        hay = [c.name, c.note or "", *(f.name for f in c.fx)]
        if any(q in h.casefold() for h in hay):
            out.append(c.summary())
    return out


def _match(value: str | None, want: str) -> bool:
    """分類の照合。完全一致を優先しつつ、部分一致も拾う。

    "eq" で "EQ" を、"dyn" で "Dynamics" と "Dynamics - Multiband" を引けるように。
    ベンダー名は表記ゆれがあるので（実機に "iZotope" と "iZotope, Inc." が併存）
    **正規化して 1 つにまとめず、部分一致で両方拾う。**
    """
    if not value:
        return False
    return want.casefold() in value.casefold()


def _counts(entries: list[dict[str, Any]], field: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for entry in entries:
        values = entry.get(field) or []
        if isinstance(values, str):
            values = [values]
        for value in values:
            counts[value] = counts.get(value, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def _menu(
    entries: list[dict[str, Any]],
    tags_folders: dict[str, int],
    chains: list[dict[str, Any]],
    templates: list[dict[str, Any]],
) -> dict[str, Any]:
    """目次。ここから category / vendor / folder を選ばせる。"""
    vendors = _counts(entries, "vendor")
    shown = dict(list(vendors.items())[:VENDOR_MENU_LIMIT])
    menu: dict[str, Any] = {
        "total": len(entries),
        "categories": _counts(entries, "categories"),
        "vendors": shown,
        "uncategorized": sum(1 for e in entries if not e["categories"]),
        "hint": "category / vendor / folder / query のどれかを渡すと"
        "その一覧が返る（例 category='Dynamics'、vendor='iZotope'）",
    }
    if len(vendors) > len(shown):
        menu["vendors_omitted"] = len(vendors) - len(shown)
    if tags_folders:
        menu["folders"] = tags_folders
        menu["hint"] += "。folders は FX ブラウザで自分で作ったフォルダなので当たりが良い"
    if chains:
        menu["chains"] = chains[:CHAIN_MENU_LIMIT]
        if len(chains) > CHAIN_MENU_LIMIT:
            menu["chains_omitted"] = len(chains) - CHAIN_MENU_LIMIT
        menu["hint"] += "。chains は保存済みの FX チェーンで、add_fx(chain=名前) で丸ごと挿せる"
    if templates:
        menu["templates"] = templates[:CHAIN_MENU_LIMIT]
        if len(templates) > CHAIN_MENU_LIMIT:
            menu["templates_omitted"] = len(templates) - CHAIN_MENU_LIMIT
        menu["hint"] += "。templates は保存済みのトラックで、add_track(template=名前) で作れる"
    return menu


def find_fx(
    tr: Transport,
    *,
    query: str | None = None,
    category: str | None = None,
    vendor: str | None = None,
    folder: str | None = None,
    type: str | None = None,
    instruments: bool | None = None,
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """インストール済みプラグインを絞り込む。引数がなければ目次を返す。"""
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError(f"limit は 1 以上の整数で指定してください: {limit!r}")
    limit = min(limit, MAX_LIMIT)

    entries, resource = _installed(tr)
    saved = fxchain.list_chains(resource) if resource is not None else []
    templates = tracktemplate.list_templates(resource) if resource is not None else []
    folder_counts = {
        name: sum(1 for e in entries if name in (e.get("folders") or []))
        for name in sorted({f for e in entries for f in (e.get("folders") or [])})
    }

    if not any(x is not None for x in (query, category, vendor, folder, type, instruments)):
        return _menu(entries, folder_counts, _chain_rows(saved, None),
                     [t.summary() for t in templates])

    matched = entries
    if query:
        matched = [e for e in matched if _match(e["name"], query)]
    if category:
        matched = [e for e in matched if any(_match(c, category) for c in e["categories"])]
    if vendor:
        matched = [e for e in matched if _match(e["vendor"], vendor)]
    if folder:
        matched = [e for e in matched if any(_match(f, folder) for f in e.get("folders") or [])]
    if type:
        want = type.casefold().rstrip("i")
        matched = [e for e in matched if e["type"].casefold().rstrip("i") == want]
    if instruments is not None:
        matched = [e for e in matched if bool(e.get("instrument")) is instruments]

    # フォルダ（ユーザーが自分で選んだもの）を先頭に出す。打ち切られても
    # 「よく使うやつ」は必ず残る。
    matched.sort(key=lambda e: (not e.get("folders"), e["name"].casefold()))

    result: dict[str, Any] = {
        "total": len(entries),
        "matched": len(matched),
        "fx": matched[:limit],
    }
    # チェーンは名前で探すものなので query のときだけ当てる（category などでは絞れない）
    chain_hits = _chain_rows(saved, query) if query else []
    if chain_hits:
        result["chains"] = chain_hits[:CHAIN_MENU_LIMIT]
    template_hits = [
        t.summary()
        for t in templates
        if query and any(_match(h, query) for h in (t.name, *t.tracks, *(f.name for f in t.fx)))
    ]
    if template_hits:
        result["templates"] = template_hits[:CHAIN_MENU_LIMIT]
    if len(matched) > limit:
        result["truncated"] = True
        result["vendors"] = _counts(matched, "vendor")
        result["categories"] = _counts(matched, "categories")
        result["hint"] = "多すぎるので vendor か folder を足して絞ること"
    if not matched and not chain_hits and not template_hits:
        # 0 件で終わらせない。**次の 1 手が同じ返り値の中にある**ようにする。
        result["categories"] = _counts(entries, "categories")
        result["vendors"] = dict(list(_counts(entries, "vendor").items())[:VENDOR_MENU_LIMIT])
        if folder_counts:
            result["folders"] = folder_counts
        result["hint"] = "一致なし。上の一覧にある綴りで指定し直すこと"
    return result
