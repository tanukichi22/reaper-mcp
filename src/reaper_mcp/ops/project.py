"""L1 ops: プロジェクト全体。

この層は **MCP には露出しない**。素の Python ライブラリとして好きなだけ増やしてよい。
L2 のツールがここから必要なものを合成する。
"""

from __future__ import annotations

import os
from typing import Any

from ..core.luagen import build_chunk, lua_literal
from ..transport.base import Transport

__all__ = ["ping", "project_state", "project"]


_PING = build_chunk(
    """
return {
  reaper_version = _R.GetAppVersion(),
  project_name   = _R.GetProjectName(0, ""),
  track_count    = _R.CountTracks(0),
  tempo          = _R.Master_GetTempo(),
  play_state     = _R.GetPlayState(),
}
"""
)


def ping(tr: Transport) -> dict[str, Any]:
    """疎通確認。副作用なし。"""
    return tr.call(_PING)


def project_state(tr: Transport, *, include_fx: bool = True) -> dict[str, Any]:
    """トラック一覧・テンポ・カーソル等をひとまとめに取得する（1 往復）。"""
    body = f"""
local include_fx = {lua_literal(include_fx)}
local n = _R.CountTracks(0)
local tracks = arr({{}})

for i = 0, n - 1 do
  local tr = _R.GetTrack(0, i)
  local t = track_summary(tr, i)
  if include_fx and t.fx_count > 0 then
    local fx = arr({{}})
    for j = 0, t.fx_count - 1 do
      fx[#fx + 1] = {{
        index   = j,
        name    = fx_name(tr, j),
        -- 同名の FX が 2 つあると名前では指せない。**LLM に見えない取っ手は取っ手ではない**
        -- ので、set_fx にそのまま渡せる guid をここで出す。
        guid    = fx_guid(tr, j),
        enabled = _R.TrackFX_GetEnabled(tr, j),
        offline = _R.TrackFX_GetOffline(tr, j),
      }}
    end
    t.fx = fx
  end
  tracks[#tracks + 1] = t
end

local ts_start, ts_end = _R.GetSet_LoopTimeRange(false, false, 0, 0, false)
local _, project_path = _R.EnumProjects(-1, "")
local sig_num, sig_den, start_bpm = _R.TimeMap_GetTimeSigAtTime(0, 0)
local cursor = _R.GetCursorPosition()

return {{
  reaper_version = _R.GetAppVersion(),
  project_name   = _R.GetProjectName(0, ""),
  project_path   = project_path,
  dirty          = _R.IsProjectDirty(0) == 1,
  tempo          = start_bpm,
  time_sig       = arr({{ sig_num, sig_den }}),
  tempo_map      = list_tempo_map(),
  cursor         = cursor,
  cursor_mbt     = time_to_mbt(cursor),
  play_state     = _R.GetPlayState(),
  play_position  = _R.GetPlayPosition(),
  time_selection = arr({{ ts_start, ts_end }}),
  loop           = _R.GetSetRepeat(-1) == 1,
  -- マーカー一覧はここに乗せる。ツール枠を使わせない
  markers        = list_markers(),
  track_count    = n,
  tracks         = tracks,
}}
"""
    return tr.call(build_chunk(body))


# ---------------------------------------------------------------------------
# プロジェクトの保存・開く・新規
#
# 保存していない変更があるときに open / new を呼ぶと REAPER は**モーダルの確認
# ダイアログ**を出してブリッジごと止まる（render の上書き確認と同じ種類の事故。
# 実測で 130 秒止まった）。だから「止めて返す」を先に行い、REAPER にダイアログを
# 出させない。このガードは**同じチャンクの先頭**で行う（往復を増やさない）。
#
# 使う API（REAPER 公式）:
#   * EnumProjects(-1, "") — 現在の (proj, filename)。未保存は filename が空。
#   * Main_SaveProject(proj, false) — 現在の場所へ上書き保存（未保存なら失敗）。
#   * Main_SaveProjectEx(proj, path, 8) — 新しいファイル名で保存。
#   * Main_openProject("noprompt:" .. path) — 保存確認を出さずに開く。
#   * Main_OnCommand(40023, 0) — 空のプロジェクトを新規（40023 = File: New project）。
#   * IsProjectDirty(0) で未保存を判断する。
# ---------------------------------------------------------------------------

_ACTIONS = ("save", "save_as", "open", "new", "tabs", "switch")

#: open / new が未保存の変更で止まるときの案内。チャンク内の error() に埋め込む。
_DIRTY_GUARD_MSG = (
    "未保存の変更があります。open / new は REAPER の確認ダイアログで止まるため、"
    "先に project(action=\"save\") で保存するか、変更を破棄すると決めてから呼んでください"
)


#: 開いているタブを並べる。id は ReaProject のポインタで、開いている間は並べ替えても変わらない。
#: **ポインタを Lua に戻して使わない**（閉じたタブのものだと REAPER が落ちる）。毎回並べ直して照合する。
_LIST_TABS = """
local function list_tabs()
  local current = _R.EnumProjects(-1, "")
  local tabs, projs = arr({}), {}
  local i = 0
  while true do
    local proj, path = _R.EnumProjects(i, "")
    if not proj then break end
    projs[i + 1] = proj
    tabs[i + 1] = {
      index = i, id = tostring(proj), name = _R.GetProjectName(proj, ""),
      path = path or "", dirty = _R.IsProjectDirty(proj) ~= 0, active = proj == current,
    }
    i = i + 1
  end
  return tabs, projs
end
"""

#: 照合は id → パス → 名前 → 名前の一部 の順。複数に当たったら選ばずに止める。
_SWITCH_TAB = r"""
local tabs, projs = list_tabs()
local function describe(list)
  local out = {}
  for _, t in ipairs(list) do
    out[#out + 1] = string.format("%d: %s (id=%s, path=%s)", t.index,
      t.name ~= "" and t.name or "(未保存)", t.id, t.path ~= "" and t.path or "なし")
  end
  return table.concat(out, " / ")
end
local hits = {}
if type(want) == "number" then
  hits[1] = tabs[want + 1]
else
  local key = want:lower()
  local slashed = key:gsub("\\", "/")
  local tests = {
    function(t) return t.id == want end,
    function(t) return t.path ~= "" and t.path:lower():gsub("\\", "/") == slashed end,
    function(t)
      local name = t.name:lower()
      return name ~= "" and (name == key or name:gsub("%.rpp$", "") == key)
    end,
    function(t) return t.name:lower():find(key, 1, true) ~= nil end,
  }
  for _, test in ipairs(tests) do
    for _, t in ipairs(tabs) do
      if test(t) then hits[#hits + 1] = t end
    end
    if #hits > 0 then break end
  end
end
if #hits == 0 then
  error("タブが見つかりません: " .. tostring(want) .. "。開いているタブ: " .. describe(tabs), 0)
end
if #hits > 1 then
  error("複数のタブに一致しました。id で指定してください: " .. describe(hits), 0)
end
local target = projs[hits[1].index + 1]
_R.SelectProjectInstance(target)
if _R.EnumProjects(-1, "") ~= target then error("タブの切り替えを確認できません", 0) end
return { { switched = not hits[1].active, tabs = (list_tabs()) } }
"""


def _require_tab(tab: Any) -> int | str:
    if tab is None:
        raise ValueError('switch には tab が要ります。action="tabs" で一覧を見て指定してください')
    if isinstance(tab, bool) or not isinstance(tab, (int, str)):
        raise ValueError("tab は index（0 始まり）か id / パス / 名前で指定してください")
    if isinstance(tab, int):
        if tab < 0:
            raise ValueError("tab の index は 0 以上で指定してください")
        return tab
    if not tab.strip():
        raise ValueError("tab は空でない文字列で指定してください")
    return tab.strip()


def _require_rpp_abspath(path: Any) -> str:
    """``open`` / ``save_as`` の path を検証し、正規化した絶対 .rpp パスを返す。

    相対パスは「プロジェクトフォルダ基準」という曖昧さと、解決に余分な往復が要る
    ため受け付けない。保存先・開く先ともに **.rpp の絶対パス**を要求する。
    """
    if path is None:
        raise ValueError(
            "path を指定してください。open / save_as は保存先または開くファイルの "
            ".rpp 絶対パスが要ります"
        )
    if not isinstance(path, str) or not path.strip():
        raise ValueError("path は空でない文字列で指定してください")
    text = path.strip()
    if "\0" in text or not os.path.isabs(text):
        raise ValueError(
            f"path は絶対パスで指定してください（相対パスは使えません）: {text!r}"
        )
    if not text.lower().endswith(".rpp"):
        raise ValueError(
            f"path は .rpp プロジェクトファイルの絶対パスで指定してください: {text!r}"
        )
    return text


def project(
    tr: Transport,
    action: str,
    *,
    path: str | None = None,
    tab: int | str | None = None,
) -> dict[str, Any]:
    """プロジェクトの保存・新規・開く・タブの一覧と切り替え。**REAPER に確認ダイアログを出させない。**

    `action` は ``save``（上書き保存）/ ``save_as``（別名保存）/ ``open`` /
    ``new`` / ``tabs``（タブの一覧）/ ``switch``（タブの切り替え）のいずれか。**1 action = 1 往復**で、未保存ガードも同じチャンク内で行う。

    - ``save`` は現在の場所へ上書き保存。未保存（名前が無い）なら失敗して返す。
    - ``save_as`` は ``path``（.rpp 絶対パス）へ保存。**既に存在するファイルは
      上書きしない**（拒否して返す）。
    - ``open`` は ``path``（.rpp 絶対パス）を開く。存在しないパスは開かない。
    - ``new`` は空のプロジェクトを新規。
    - ``open`` / ``new`` は**保存していない変更があると失敗して返す**。
      REAPER の確認ダイアログで止まるのを避けるため。
    - ``switch`` は ``tab`` を前面に出し、**元には戻さない**。何も閉じないので
      未保存の変更があっても切り替えられる。
    - 開く・新規・保存は破壊的なので、``--read-only`` のときはツール自体が出ない。
    """
    if not isinstance(action, str):
        raise ValueError('action は "save" / "save_as" / "open" / "new" / "tabs" / "switch" のいずれかです')
    action = action.strip().lower()
    if action not in _ACTIONS:
        raise ValueError(
            f'未知の action です: {action!r}（使えるのは {" / ".join(_ACTIONS)}）'
        )

    if tab is not None and action != "switch":
        # 黙って無視すると、前面の別のプロジェクトを保存したことに気づけない
        raise ValueError(
            'tab は action="switch" でだけ使えます。他の操作は前面のタブに当たるので、先に switch してください'
        )
    if action == "tabs":
        body = _LIST_TABS + "return { { tabs = (list_tabs()) } }"
        return tr.call(build_chunk(body), undo=None)[0]
    if action == "switch":
        body = f"local want = {lua_literal(_require_tab(tab))}\n" + _LIST_TABS + _SWITCH_TAB
        return tr.call(build_chunk(body), undo=None)[0]

    # path の検証は Python 側で済ませる（REAPER を呼ぶ前に止める）。
    if action in ("save_as", "open"):
        full = _require_rpp_abspath(path)
    else:
        full = None

    # save_as は上書きしない。既存ファイルは拒否する（REAPER に渡さない）。
    if action == "save_as":
        if os.path.exists(full) or os.path.islink(full):
            raise ValueError(
                f"保存先のファイルは既に存在します（上書きしません）: {full}。"
                "別の名前で保存するか、既存のファイルを先に移動してください"
            )

    # open は存在する .rpp だけを開く。無いパスは REAPER を呼ばずに止める。
    if action == "open":
        if not os.path.exists(full) or os.path.isdir(full):
            raise ValueError(
                f"'{full}' が見つかりません。存在する .rpp プロジェクトファイルを指定してください"
            )

    if action == "save":
        # 現在のパスへ上書き保存。未保存（パスが無い）なら save_as を促す。
        # EnumProjects の戻り値 path が空なら未保存 = Main_SaveProject に渡しては
        # いけない（REAPER が保存ダイアログを出す）。
        body = "\n".join([
            'local proj, path = _R.EnumProjects(-1, "")',
            "if path == nil or path == '' then",
            '  error("プロジェクトがまだ保存されていません。先に save_as で名前を付けて保存してください", 0)',
            "end",
            "_R.Main_SaveProject(proj, false)",
            'local current, active = _R.EnumProjects(-1, "")',
            'if current ~= proj or _R.IsProjectDirty(0) ~= 0 or not _R.file_exists(active) then error("保存を確認できません", 0) end',
            "return { { saved = true, path = active or '', "
            'name = _R.GetProjectName(0, ""), dirty = _R.IsProjectDirty(0) == 1 } }',
        ])

    elif action == "save_as":
        body = "\n".join([
            'local proj, _ = _R.EnumProjects(-1, "")',
            f"local full = {lua_literal(full)}",
            'if _R.file_exists(full) then error("別名保存先が既に存在します", 0) end',
            "_R.Main_SaveProjectEx(proj, full, 8)",
            'if _R.IsProjectDirty(0) ~= 0 or not _R.file_exists(full) then error("別名保存を確認できません", 0) end',
            'local _, active = _R.EnumProjects(-1, "")',
            "return { { saved = true, path = active or '', "
            'name = _R.GetProjectName(0, ""), dirty = _R.IsProjectDirty(0) == 1 } }',
        ])

    elif action == "open":
        # 未保存ガードはチャンク内で行う（往復を増やさない）。`noprompt:` で保存確認を
        # 出させない。envelope 等は新しく開いたプロジェクトに切り替わる。
        body = "\n".join([
            "if _R.IsProjectDirty(0) == 1 then",
            f"  error({lua_literal(_DIRTY_GUARD_MSG)}, 0)",
            "end",
            f"local full = {lua_literal(full)}",
            '-- "noprompt:" を付けるので、REAPER は保存確認ダイアログを出さない',
            'if not _R.file_exists(full) then error("開くファイルがありません", 0) end',
            '_R.Main_openProject("noprompt:" .. full)',
            'local _, active = _R.EnumProjects(-1, "")',
            "return { { opened = true, path = active or '', "
            'name = _R.GetProjectName(0, ""), dirty = _R.IsProjectDirty(0) == 1 } }',
        ])

    else:  # action == "new"
        body = "\n".join([
            "if _R.IsProjectDirty(0) == 1 then",
            f"  error({lua_literal(_DIRTY_GUARD_MSG)}, 0)",
            "end",
            "_R.Main_OnCommand(40023, 0)",
            'local _, active = _R.EnumProjects(-1, "")',
            "return { { opened = true, path = active or '', "
            'name = _R.GetProjectName(0, ""), dirty = _R.IsProjectDirty(0) == 1 } }',
        ])

    result = tr.call(build_chunk(body), undo=None)[0]
    if full and os.path.normcase(result["path"]) != os.path.normcase(full):
        raise RuntimeError(f"{action} 後のプロジェクトが指定したパスと異なります: {result['path']}")
    if action == "new" and result["path"]:
        raise RuntimeError("新規プロジェクトへの切り替えを確認できません")
    return result
