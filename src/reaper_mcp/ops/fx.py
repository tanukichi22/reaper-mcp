"""L1 ops: FX。

**生のパラメータ値を受け取らない・返さない。**
``TrackFX_GetParam`` が返す「値」はプラグインごと・パラメータごとに単位が違い、
範囲外は黙ってクランプされる。「80Hz でハイパス」のつもりが「24kHz でハイパス」になり、
返り値は成功に見える（実測）。
ユーザーと LLM が扱う単位は **表示値**（``"80.0 Hz"``）だけにして、
値合わせは Lua 側の二分探索に一本化する。探索と書き込みの目盛りは内部で生値の範囲に揃える
（ReaEQ の Gain は正規化値の目盛りだと表示と音がずれる。core/luagen.py の FX 節）。

挿入コストはプラグイン次第で 3 桁変わる（ReaComp ~2ms / iZotope Ozone 11 ~1258ms）。
``add_fx`` は個数ではなく **累計 3 秒** で打ち切る。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..core.luagen import build_chunk, lua_literal
from ..core.units import parse_fx_value
from ..transport.base import Transport
from .item import check_item_spec
from .track import UNSET, _Unset, check_track_spec

__all__ = ["add_fx", "set_fx", "check_fx_spec", "check_fx_target", "fx_targets", "normalize_params"]

#: アイテムの今のテイクに FX を挿す・変えるときに、本体の前に置く。
#:
#: FX の関数（core/luagen.py）は ``TrackFX_*(トラック, …)`` で書いてある。テイクにも同じ形の
#: ``TakeFX_*(テイク, …)`` があるので、``_R`` を差し替えて振り替える。二分探索や候補出しは共通のまま。
#: 形が違うもの・テイクに無いもの（REAPER 7.80 で確認）だけを個別に埋める:
#:
#: * ``AddByName`` に recFX の引数が無い
#: * 楽器の判定が無い → 常に「楽器なし」
#: * ReaEQ の帯域の API が無い → ``BANDTYPE<n>`` / ``BANDENABLED<n>`` で同じものを組み立てる。
#:   パラメータは 1 帯域 3 個（周波数・ゲイン・幅）の並びで、``SetNamedConfigParm`` の返り値は当てにならない
_TAKE_TARGETS_LUA = """\
local targets, take_info = {}, {}
for _, t in ipairs(resolve_items(TRACK, ITEM)) do
  local take = _R.GetActiveTake(t.item)
  if take == nil then
    error(string.format("トラック '%s' のアイテム %s（%s）は空なので FX を挿せません",
      track_name(t.tr), item_guid(t.item), time_to_mbt(item_pos(t.item))), 0)
  end
  local nm = item_display_name(take, take_source_info(take))
  take_info[take] = { track = track_name(t.tr), item = item_guid(t.item), take = nm,
    label = string.format("%s のアイテム %s（%s）", track_name(t.tr), nm, time_to_mbt(item_pos(t.item))) }
  targets[#targets + 1] = { tr = take }
  touch_item(t.tr, t.item)
end
local real = _R
local shim = {
  GetSetMediaTrackInfo_String = function(p, ...)
    if take_info[p] then return true, take_info[p].label end
    return real.GetSetMediaTrackInfo_String(p, ...)
  end,
  TrackFX_AddByName = function(p, name, _, at) return real.TakeFX_AddByName(p, name, at) end,
  TrackFX_CopyToTrack = function(...) return real.TakeFX_CopyToTake(...) end,
  TrackFX_GetInstrument = function() return -1 end,
}
local function band_value(p, j, key, band)
  local ok, v = real.TakeFX_GetNamedConfigParm(p, j, key .. band)
  return ok and tonumber(v) or nil
end
function shim.TrackFX_GetEQParam(p, j, i)
  if band_value(p, j, "BANDTYPE", 0) == nil then return false end
  local band = i // 3
  if band_value(p, j, "BANDTYPE", band) == nil then return true, -1, 0, -1 end
  return true, band, 0, i % 3
end
function shim.TrackFX_GetEQBandEnabled(p, j, band) return band_value(p, j, "BANDENABLED", band) == 1 end
function shim.TrackFX_SetEQBandEnabled(p, j, band, _, on)
  real.TakeFX_SetNamedConfigParm(p, j, "BANDENABLED" .. band, on and "1" or "0")
end
_R = setmetatable(shim, { __index = function(t, k)
  local v = k:find("^TrackFX_") and real["TakeFX_" .. k:sub(9)] or real[k]
  rawset(t, k, v)
  return v
end })
local track_fx_summary = fx_summary
fx_summary = function(p, j)
  local row, info = track_fx_summary(p, j), take_info[p]
  row.track, row.item, row.take = info.track, info.item, info.take
  return row
end"""


def check_fx_target(track: Any, item: Any) -> None:
    """``track`` だけならトラックの FX、``item`` があればそのアイテムの今のテイクの FX。"""
    if track is None and item is None:
        raise ValueError("track か item を指定してください（item だけでも指せます）")
    if track is not None:
        check_track_spec(track)
    if item is not None:
        check_item_spec(item)


def fx_targets(track: Any, item: Any) -> str:
    """対象を ``targets`` に入れる Lua。各要素の ``tr`` を FX の関数にそのまま渡せる。"""
    if item is None:
        return f"local targets = resolve_tracks({lua_literal(track)})"
    # 名前に "ITEM" などが入っていても壊れないよう、1 回の走査で置き換える
    head, rest = _TAKE_TARGETS_LUA.split("TRACK, ITEM", 1)
    return f"{head}{lua_literal(track)}, {lua_literal(item)}{rest}"


def check_fx_spec(fx: Any, *, what: str = "fx") -> None:
    """FX 指定が「名前 / guid / index / その配列」の形をしているか確かめる。"""
    if isinstance(fx, (str, int)) and not isinstance(fx, bool):
        return
    if isinstance(fx, (list, tuple)):
        if not fx:
            raise ValueError(f"{what} が空の配列です")
        if all(isinstance(one, (str, int)) and not isinstance(one, bool) for one in fx):
            return
        raise TypeError(f"{what} の配列には FX 名(str)かインデックス(int)だけを入れてください")
    raise TypeError(f"{what} は FX 名(str)・guid・インデックス(int)、またはその配列で指定してください")


def check_plugin_names(fx: Any) -> list[str]:
    """``add_fx`` の ``fx``。挿すのは名前だけ（index では挿せない）。"""
    names = list(fx) if isinstance(fx, (list, tuple)) else [fx]
    if not names:
        raise ValueError("fx が空の配列です")
    for one in names:
        if not isinstance(one, str) or not one.strip():
            raise TypeError(
                'fx はプラグイン名（例 "ReaEQ"）かその配列で指定してください: ' f"{one!r}"
            )
    return [one.strip() for one in names]


def _param_spec(key: str | int) -> str | int:
    """数字だけのキー（``"9"``）はパラメータ index にする。

    MCP の ``params`` は JSON なので **キーは必ず文字列** で届く。
    これを名前として探すと、同名パラメータのエラーが案内した index が通らない。
    """
    if isinstance(key, str) and key.strip().isdecimal():
        return int(key.strip())
    return key


def normalize_params(params: Any, *, normalized: bool = False) -> list[dict[str, Any]]:
    """``{パラメータ: 値}`` を **順序を保った配列** にする。

    dict のまま Lua に渡すとテーブルになって順序が失われ、
    「帯域を有効にしてから周波数を設定する」が逆に走りうる。
    """
    if not isinstance(params, Mapping):
        raise TypeError(
            'params は {"パラメータ名": 値} で指定してください'
            '（例 {"freq_high_pass_5": "80Hz"}）: ' f"{params!r}"
        )
    if not params:
        raise ValueError('params が空です（例 {"freq_high_pass_5": "80Hz"}）')

    out: list[dict[str, Any]] = []
    for key, value in params.items():
        if isinstance(key, bool) or not isinstance(key, (str, int)):
            raise TypeError(
                f"params のキーはパラメータ名か 0 始まりの index で指定してください: {key!r}"
            )
        try:
            spec = parse_fx_value(value, normalized=normalized)
        except ValueError as exc:
            raise type(exc)(f"params[{key!r}]: {exc}") from None
        out.append({"param": _param_spec(key), "value": spec})
    return out


def _at_index(at: Any, *, what: str) -> int | None:
    if at is None:
        return None
    if isinstance(at, bool) or not isinstance(at, int):
        raise TypeError(f"{what} は 0 始まりの整数で指定してください")
    if at < 0:
        raise ValueError(f"{what} は 0 以上で指定してください")
    return at


# --------------------------------------------------------------------------
# add_fx
# --------------------------------------------------------------------------


def add_fx(
    tr: Transport,
    track: Any,
    fx: str | list[str],
    *,
    at: int | None = None,
    preset: str | None = None,
    params: Mapping[str, Any] | None = None,
    item: Any = None,
) -> dict[str, Any]:
    """FX チェインに FX を挿す。複数トラック × 複数 FX でも 1 往復・1 undo。

    **同じ FX が既にあっても挿す。** 2 段 EQ や直列コンプは正当な使い方なので止めない。
    ただしチェーンに同名が 2 つ以上できたら ``duplicate_of`` を立てて、
    以後は guid で指すよう返り値で伝える。

    **挿入は累計 3 秒で打ち切る**（1 個目は何があっても挿す）。
    打ち切ったぶんは ``skipped`` に入れて返し、**エラーにはしない** ——
    挿せたものは正しく挿せているので、エラーにすると
    「エラーなのに FX は増えている」部分適用になる。
    """
    check_fx_target(track, item)
    names = check_plugin_names(fx)
    slot = _at_index(at, what="at")
    if preset is not None and not isinstance(preset, str):
        raise TypeError("preset はプリセット名（文字列）で指定してください")
    plan = normalize_params(params) if params else []

    body = "\n".join(
        [
            f"local names = {lua_literal(names)}",
            f"local at = {lua_literal(slot)}",
            f"local preset = {lua_literal(preset)}",
            f"local params = {lua_literal(plan)}",
            fx_targets(track, item),
            "local out = arr({})",
            "local skipped = arr({})",
            "local refs = {}",
            "local t0 = _R.time_precise()",
            "local inserted = 0",
            "",
            # 設定で失敗したら挿したものを消してから止める（エラー = 何も起きていない）
            "local ok, err = pcall(function()",
            "for _, t in ipairs(targets) do",
            "  local tr = t.tr",
            "  local slot = at",
            "  for _, nm in ipairs(names) do",
            # 1 個目は何があっても挿す。そうしないと Ozone が永久に挿せない
            "    if inserted > 0 and (_R.time_precise() - t0) > FX_TIME_BUDGET then",
            "      skipped[#skipped + 1] = { track = track_name(tr), fx = nm }",
            "    else",
            "      local j, ms = insert_fx(tr, nm, slot)",
            "      inserted = inserted + 1",
            "      refs[#refs + 1] = { tr = tr, guid = fx_guid(tr, j) }",
            "      local moved = false",
            "      if at == nil then j, moved = move_instrument_to_top(tr, j) end",
            "      if preset ~= nil then apply_preset(tr, j, preset) end",
            "      local rows = nil",
            "      if #params > 0 then rows = set_params(tr, j, params) end",
            "      local info = fx_summary(tr, j)",
            "      info.elapsed_ms = ms",
            "      info.moved_to_top = moved",
            "      if preset ~= nil then info.preset = preset end",
            # 一覧（params）とは別に、設定したパラメータだけを applied に出す。
            # requested と effective が載るのはこちらだけで、一覧が省略されるほど
            # パラメータの多いプラグインではこれが唯一の手応えになる。
            "      if rows ~= nil then info.applied = rows end",
            "      local dups = duplicate_indexes(tr, j)",
            "      if #dups > 0 then info.duplicate_of = arr(dups) end",
            "      local list, total = list_params(tr, j, FX_PARAM_LIST_LIMIT)",
            "      info.param_count = total",
            "      info.params_omitted = (list == nil)",
            "      if list ~= nil then info.params = list end",
            "      out[#out + 1] = info",
            "      if slot ~= nil then slot = slot + 1 end",
            "    end",
            "  end",
            "end",
            "end)",
            "if not ok then",
            "  remove_inserted(refs)",
            "  error(tostring(err), 0)",
            "end",
            "return { fx = out, skipped = skipped, count = #out }",
        ]
    )

    on = track if item is None else item
    total = len(names) * (len(on) if isinstance(on, (list, tuple)) else 1)
    label = f"MCP: add fx ({names[0]})" if total == 1 else f"MCP: add {total} fx"
    return tr.call(build_chunk(body), undo=label)


# --------------------------------------------------------------------------
# set_fx
# --------------------------------------------------------------------------


def set_fx(
    tr: Transport,
    track: Any,
    fx: Any,
    *,
    params: Mapping[str, Any] | None = None,
    enabled: bool | None | _Unset = UNSET,
    offline: bool | None | _Unset = UNSET,
    preset: str | None = None,
    at: int | None = None,
    normalized: bool = False,
    delete: bool = False,
    item: Any = None,
) -> dict[str, Any]:
    """既存の FX のパラメータ・バイパス・プリセット・並び順を変える（``delete`` で消す）。

    ``enabled`` はチェーンのチェックボックス（``TrackFX_SetEnabled``）であって、
    プラグインが持つ ``bypass`` パラメータとは別物。
    ``get_project_state`` が返しているキーと同じ名前にしてある —— **LLM が読んだキーで
    書けること** のほうが、内部用語との一致より大事。
    """
    check_fx_target(track, item)
    check_fx_spec(fx)
    if not isinstance(normalized, bool):
        raise TypeError("normalized は true / false で指定してください")
    if not isinstance(delete, bool):
        raise TypeError("delete は true / false で指定してください")

    slot = _at_index(at, what="at")
    if preset is not None and not isinstance(preset, str):
        raise TypeError("preset はプリセット名（文字列）で指定してください")
    for flag, value in (("enabled", enabled), ("offline", offline)):
        if not isinstance(value, _Unset) and not isinstance(value, bool):
            raise TypeError(f"{flag} は true / false で指定してください")

    plan = normalize_params(params, normalized=normalized) if params else []

    if delete:
        # route(remove=True) と同じ。消しながら設定するのは意味が取れない
        if plan or preset is not None or slot is not None:
            raise ValueError("delete=True と他の設定は同時に指定できません")
        if not isinstance(enabled, _Unset) or not isinstance(offline, _Unset):
            raise ValueError("delete=True と他の設定は同時に指定できません")
        return _delete_fx(tr, track, item, fx)

    changed: list[str] = []
    lines: list[str] = []

    # **preset を先にやる。** 失敗したときに何も変わっていない状態で止まるようにする
    if preset is not None:
        lines.append("    apply_preset(tr, j, preset)")
        changed.append("preset")
    if plan:
        lines.append("    rows = set_params(tr, j, params)")
        changed.append("params")
    if not isinstance(enabled, _Unset):
        lines.append(f"    _R.TrackFX_SetEnabled(tr, j, {lua_literal(enabled)})")
        changed.append("enabled")
    if not isinstance(offline, _Unset):
        lines.append(f"    _R.TrackFX_SetOffline(tr, j, {lua_literal(offline)})")
        changed.append("offline")
    if slot is not None:
        lines.append("    j = move_fx(tr, j, at)")
        changed.append("at")

    if not changed:
        raise ValueError(
            "変更が 1 つも指定されていません"
            "（params / enabled / offline / preset / at / delete）"
        )

    body = "\n".join(
        [
            f"local fx_spec = {lua_literal(fx)}",
            f"local params = {lua_literal(plan)}",
            f"local preset = {lua_literal(preset)}",
            f"local at = {lua_literal(slot)}",
            fx_targets(track, item),
            f"local changed = arr({lua_literal(changed)})",
            "local out = arr({})",
            "for _, t in ipairs(targets) do",
            "  local tr = t.tr",
            # 先に全部解決してから触る。並べ替えで index がずれても guid なら追える
            "  local hits = resolve_fxs(tr, fx_spec)",
            "  for _, hit in ipairs(hits) do",
            "    local j = fx_index_of_guid(tr, hit.guid)",
            "    local rows = nil",
            *lines,
            "    local info = fx_summary(tr, j)",
            "    info.changed = changed",
            "    if rows ~= nil then info.params = rows end",
            "    out[#out + 1] = info",
            "  end",
            "end",
            "return { fx = out, count = #out }",
        ]
    )

    label = f"MCP: set fx ({', '.join(changed)})"
    return tr.call(build_chunk(body), undo=label)


def _delete_fx(tr: Transport, track: Any, item: Any, fx: Any) -> dict[str, Any]:
    body = "\n".join(
        [
            f"local fx_spec = {lua_literal(fx)}",
            fx_targets(track, item),
            "local out = arr({})",
            "for _, t in ipairs(targets) do",
            "  local tr = t.tr",
            "  local hits = resolve_fxs(tr, fx_spec)",
            # 後ろから消す。前から消すと残りの index がずれる
            "  table.sort(hits, function(a, b) return a.idx > b.idx end)",
            "  for _, hit in ipairs(hits) do",
            "    local j = fx_index_of_guid(tr, hit.guid)",
            "    out[#out + 1] = fx_summary(tr, j)",  # 消す前に記録する
            "    if not _R.TrackFX_Delete(tr, j) then",
            '      error(string.format("トラック \'%s\' の FX %d を消せませんでした",',
            "        track_name(tr), j), 0)",
            "    end",
            "  end",
            "end",
            "return { deleted = out, count = #out }",
        ]
    )
    return tr.call(build_chunk(body), undo="MCP: delete fx")
