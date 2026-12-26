"""L1 ops: 保存したトラックテンプレートからトラックを作る。

読み込みは ``Main_openProject`` に ``.RTrackTemplate`` を渡すだけ（今のプロジェクトに足される）。
REAPER 7.80 で実測した挙動:

* 足されるのは**選択トラックの直後**。末尾がフォルダの最後の子だと、その中に入ってしまう。
  なので入れたい位置に空のトラックを 1 本置いて選び、読み込んだあとで消す
* センドはテンプレートの中の相手に張り直される。guid は空いていれば保存時のものが使われる
* 1 つの undo ブロックに入る
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core import tracktemplate
from ..core.luagen import build_chunk, lua_literal
from ..transport.base import Transport
from .plugin import installed_idents

__all__ = ["add_from_template"]

#: 音源を含むテンプレートは読み込みに時間がかかる
LOAD_TIMEOUT = 120.0

_WHERE = build_chunk(
    "local _, project = _R.EnumProjects(-1)\n"
    "return { resource = _R.GetResourcePath(), project = project, media = _R.GetProjectPathEx(0) }"
)

_LOAD = """
for _, nm in ipairs(names) do assert_name_free(nm) end
local before = _R.CountTracks(0)
local base = at or before
if base > before then base = before end
local selected = {}
for i = 0, before - 1 do
  local t = _R.GetTrack(0, i)
  if _R.IsTrackSelected(t) then selected[#selected + 1] = t end
end
_R.InsertTrackAtIndex(base, false)
local marker = _R.GetTrack(0, base)
_R.SetOnlyTrackSelected(marker)
local ok, err = pcall(function() _R.Main_openProject(path) end)
_R.DeleteTrack(marker)
local added = _R.CountTracks(0) - before
for i = 0, _R.CountTracks(0) - 1 do _R.SetTrackSelected(_R.GetTrack(0, i), false) end
for _, t in ipairs(selected) do _R.SetTrackSelected(t, true) end
if not ok then error(err, 0) end
if added <= 0 then error(string.format("テンプレート '%s' を読み込めませんでした", label), 0) end
local out = arr({})
for i = 0, added - 1 do
  local t = _R.GetTrack(0, base + i)
  if rename then _R.GetSetMediaTrackInfo_String(t, "P_NAME", names[i + 1], true) end
  out[#out + 1] = track_summary(t, base + i)
end
_R.TrackList_AdjustWindows(false)
return { template = label, tracks = out, count = #out, track_count = _R.CountTracks(0) }
"""


def add_from_template(
    tr: Transport,
    template: str,
    name: str | list[str] | None = None,
    *,
    at: int | None = None,
) -> dict[str, Any]:
    """``TrackTemplates/`` のテンプレートからトラックを作る。1 undo。

    ``name`` はテンプレートの中のトラックに順に付ける名前（本数が合わなければ止まる）。
    開く前に、名前の衝突・無いプラグイン・無い音声ファイルを調べて、あれば何もせずに断る。
    """
    if at is not None and (isinstance(at, bool) or not isinstance(at, int) or at < 0):
        raise ValueError("at は 0 以上の整数で指定してください")
    names = [name] if isinstance(name, str) else name
    if names is not None and not (
        isinstance(names, (list, tuple))
        and names
        and all(isinstance(n, str) and n.strip() for n in names)
    ):
        raise ValueError("name は空でない文字列か、その配列で指定してください")

    where = tr.call(_WHERE)
    resource = Path(where["resource"])
    info = tracktemplate.resolve_template(tracktemplate.list_templates(resource), template)
    if not info.tracks:
        raise ValueError(f"テンプレート '{info.name}' にトラックが入っていません")
    if names is not None and len(names) != len(info.tracks):
        raise ValueError(
            f"テンプレート '{info.name}' のトラックは {len(info.tracks)} 本ですが、"
            f"name は {len(names)} 個です（中身: {' / '.join(info.tracks)}）"
        )
    final = list(names) if names is not None else list(info.tracks)
    folded = [n.lower() for n in final if n]
    if len(set(folded)) != len(folded):
        raise ValueError(
            f"同じ名前のトラックが 2 本できてしまいます: {' / '.join(final)}。"
            "name に全トラック分の名前を配列で渡してください"
        )

    bases = [resource, info.path.parent]
    if where.get("media"):
        bases.append(Path(where["media"]))
    if where.get("project"):
        bases.append(Path(where["project"]).parent)
    lost = tracktemplate.missing_media(info, bases)
    if lost:
        raise ValueError(
            f"テンプレート '{info.name}' が使う音声ファイルが見つかりません: "
            + " / ".join(lost[:5])
            + "。開くと REAPER がダイアログを出して止まるので、読み込んでいません"
        )
    if info.fx:
        absent = tracktemplate.missing_fx(info, installed_idents(tr))
        if absent:
            raise ValueError(
                f"テンプレート '{info.name}' に、この PC に入っていないプラグインがあります: "
                + " / ".join(absent)
                + "。開くと REAPER がダイアログを出して止まるので、読み込んでいません"
            )

    body = "\n".join(
        [
            f"local path = {lua_literal(info.path.as_posix())}",
            f"local label = {lua_literal(info.name)}",
            f"local names = {lua_literal(final)}",
            f"local rename = {lua_literal(names is not None)}",
            f"local at = {lua_literal(at)}",
            _LOAD,
        ]
    )
    return tr.call(
        build_chunk(body), undo=f"MCP: add template ({info.name})", timeout=LOAD_TIMEOUT
    )
