"""L1 ops: 1 つのパラメータを、測りながら目標値に合わせる。

試行のたびに「値を変える → 書き出す → 元の値に戻す」を **1 つのチャンク**で行う。
試行の合間に何が落ちても、プロジェクトの値は元のまま残る。決まった値だけを最後に undo 付きで書く。
"""

from __future__ import annotations

import math
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..analysis import missing_dependency
from ..core.luagen import build_chunk, lua_literal
from ..core.units import parse_db, parse_fx_value
from ..transport.base import Transport
from . import render as render_ops
from .fx import check_fx_spec

__all__ = ["tune", "next_point", "LOUDNESS", "BANDS", "MASTER"]

#: マスターの指し方。snapshot と同じ綴り
MASTER = "MASTER"

LOUDNESS = render_ops.LOUDNESS_KEYS
BANDS = ("sub", "low", "low_mid", "mid", "high_mid", "presence", "air")

#: 許容差の既定
TOLERANCE = {**dict.fromkeys(LOUDNESS, 0.3), "true_peak_dbtp": 0.2, **dict.fromkeys(BANDS, 0.5)}

MIN_RENDERS, MAX_RENDERS = 3, 12
#: 残りの見込みがこれを超えたら始めない（クライアントが先に時間切れになる）
TIME_BUDGET = 60.0
#: 今の値と両端の差がこれより小さければ、効いていないとみなす
NO_EFFECT = 0.1
#: 測れない（無音）ときの代わりの値。どんな目標よりも小さい
SILENT = -200.0


# ------------------------------------------------------------------ 探索（REAPER に触らない）


def next_point(points: Mapping[float, float], goal: float, near: float, step: int) -> float | None:
    """次に測る位置。目標をまたぐ隣どうしの 2 点の間から選ぶ。またぐ所が無ければ None。

    直線の補間と、補間と中点の中間を交互に使う（比較して決めた）。補間だけだと曲がりの強い
    パラメータで片側に張り付き、二分探索だけだと回数が増える。
    """
    xs = sorted(points)
    pairs = [(a, b) for a, b in zip(xs, xs[1:]) if (points[a] - goal) * (points[b] - goal) <= 0]
    if not pairs:
        return None
    a, b = min(pairs, key=lambda p: abs((p[0] + p[1]) / 2 - near))
    fa, fb = points[a], points[b]
    if SILENT in (fa, fb) or fa == fb:
        t = 0.5
    else:
        t = min(0.9, max(0.1, (goal - fa) / (fb - fa)))
        if step % 2:
            t = (t + 0.5) / 2
    return a + (b - a) * t


# ------------------------------------------------------------------ 引数


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _goal(target: Any, change: Any) -> tuple[str, float, bool]:
    """（測る項目, 数, 相対か）。"""
    if (target is None) == (change is None):
        raise ValueError(
            'target（{"lufs_i": -16} = この値にする）か change（{"low": -3} = 今より 3dB 下げる）の'
            "どちらか一方を指定してください"
        )
    name, spec = ("target", target) if change is None else ("change", change)
    if not isinstance(spec, Mapping) or len(spec) != 1:
        raise ValueError(f'{name} は {{"lufs_i": -16}} のように 1 項目だけ指定してください: {spec!r}')
    key, value = next(iter(spec.items()))
    if key not in TOLERANCE:
        raise ValueError(f"{name} に知らない項目があります: {key}（使えるのは {' / '.join(TOLERANCE)}）")
    if not _finite(value):
        raise ValueError(f"{name} の {key} は数値で指定してください: {value!r}")
    if key in BANDS and (reason := missing_dependency()):
        raise ValueError(f"帯域（{key}）を測るには追加のインストールが必要です。{reason}")
    return key, float(value), change is not None


def _between(between: Any, fx: Any, normalized: bool) -> list[Any]:
    if not isinstance(between, (list, tuple)) or len(between) != 2:
        raise ValueError('between は動かしてよい範囲を [端, 端] で指定してください（例 ["-12dB", "0dB"]）')
    if fx is None:
        ends = [parse_db(v) for v in between]
        if ends[0] == ends[1]:
            raise ValueError(f"between の両端が同じです: {between!r}")
        return ends
    specs = [parse_fx_value(v, normalized=normalized) for v in between]
    if any(s["kind"] == "bool" for s in specs):
        raise ValueError("on/off のパラメータは tune では合わせられません。set_fx を使ってください")
    return specs


# ------------------------------------------------------------------ Lua

# spec = { master, track, fx, param_index, norm }。x は探索で使う位置:
#   フェーダーは dB、FX は生値（範囲が読めないプラグインだけ正規化値）
_TARGET_LUA = """
local spec = __SPEC__
local tr
if spec.master then tr = _R.GetMasterTrack(0) else tr = resolve_track(spec.track) end
local fx = spec.fx ~= nil and resolve_fx(tr, spec.fx) or nil
local function get()
  if fx == nil then return _R.GetMediaTrackInfo_Value(tr, "D_VOL") end
  if spec.norm then return _R.TrackFX_GetParamNormalized(tr, fx.idx, spec.param_index) end
  return (_R.TrackFX_GetParam(tr, fx.idx, spec.param_index))
end
local function put(raw)
  if fx == nil then _R.SetMediaTrackInfo_Value(tr, "D_VOL", raw)
  elseif spec.norm then _R.TrackFX_SetParamNormalized(tr, fx.idx, spec.param_index, raw)
  else _R.TrackFX_SetParam(tr, fx.idx, spec.param_index, raw) end
end
local function to_raw(x) if fx == nil then return db2vol(x) end return x end
local function show()
  if fx == nil then return string.format("%.2f dB", vol2db(get())) end
  return param_display(tr, fx.idx, spec.param_index)
end
-- JSON を通ると桁が落ちるので、ぴったりでは比べない
local function assert_untouched(orig)
  if math.abs(get() - orig) > 1e-6 * math.max(1.0, math.abs(orig)) then
    error("途中で値が変わりました（画面で触ったか、別の操作が入りました）。もう一度呼んでください", 0)
  end
end
"""

_PLAN_LUA = """
local play = _R.GetPlayState()
if play % 2 == 1 or play >= 4 then
  error("再生・録音中です。書き出しで止まるので、停止してから呼んでください", 0)
end
local ends, env, hit = __ENDS__, nil, nil
if fx ~= nil then
  local j = fx.idx
  if _R.TrackFX_GetOffline(tr, j) or not _R.TrackFX_GetEnabled(tr, j) then
    error(string.format("'%s' がバイパスかオフラインです。set_fx で有効にしてから呼んでください", fx.name), 0)
  end
  hit = resolve_param(tr, j, __PARAM__)
  if hit.pseudo then
    error("on/off のパラメータは tune では合わせられません。set_fx を使ってください", 0)
  end
  local p = hit.index
  local row = annotate_effective(tr, j, { index = p, name = hit.name }, hit)
  if row.effective == false then error(string.format("'%s': %s", hit.name, row.note), 0) end
  spec.param_index = p
  local rlo, rhi = param_range(tr, j, p)
  spec.norm = rlo == nil
  local shape
  for i, v in ipairs(ends) do
    local x
    x, shape = param_position(tr, j, hit, v, shape)
    if spec.norm then ends[i] = x
    elseif v.kind == "normalized" then ends[i] = ENVX.normalized_to_raw(tr, j, p, x)
    else ends[i] = rlo + (rhi - rlo) * x end
  end
  env = _R.GetFXEnvelope(tr, j, p, false)
else
  env = _R.GetTrackEnvelopeByName(tr, "Volume")
end
if env ~= nil and env_flags(env) == 1 and _R.CountEnvelopePoints(env) > 0 then
  error("このパラメータにはオートメーションがあり、値を変えても上書きされます。"
    .. "write_automation で書き直すか、エンベロープを外してください", 0)
end
local raw = get()
return {
  track = spec.master and "MASTER" or track_name(tr), guid = not spec.master and track_guid(tr) or nil,
  fx = fx and fx.name or nil, fx_guid = fx and fx.guid or nil,
  param = hit and hit.name or "volume", param_index = spec.param_index, norm = spec.norm == true,
  ends = ends, raw = raw, x = fx == nil and vol2db(raw) or raw, value = show(),
}
"""

# render の実行チャンクに差し込む。元の値は Lua の中で控えて、そのまま戻す
_TRY_LUA = """
do
__TARGET__
  local orig, changed = get(), false
  assert_untouched(__ORIG__)
  hook.before = function()
    changed = true
    put(to_raw(__X__))
    hook.result = { raw = get(), value = show() }
  end
  hook.after = function() if changed then put(orig) end end
end
"""

_APPLY_LUA = """
assert_untouched(__ORIG__)
put(to_raw(__X__))
if fx == nil then _R.TrackList_AdjustWindows(false) end
return { value = show() }
"""


def _lua(template: str, spec: Mapping[str, Any], **values: Any) -> str:
    out = template.replace("__TARGET__", _TARGET_LUA)
    for key, value in {"SPEC": dict(spec), **values}.items():
        out = out.replace(f"__{key}__", lua_literal(value))
    return out


# ------------------------------------------------------------------ 測る


def _measure(tr: Transport, path: str, metric: str) -> dict[str, float | None]:
    """ラウドネスと、狙いが帯域ならその帯域（dBFS の絶対値）。"""
    got = render_ops._measure_file(tr, path, ["loudness"])
    out: dict[str, float | None] = {k: got.get(k) for k in LOUDNESS}
    if metric in BANDS:
        from ..analysis import mix

        rows = mix.analyze_track(path)["band_dynamics"]["bands"]
        out[metric] = next(float(r["mean_db"]) for r in rows if r["band"] == metric)
    return out


_REASONS = {
    "out_of_reach": "この範囲では目標に届きません。between を広げるか、別のパラメータを使ってください",
    "no_effect": "値を変えても測った数字がほとんど動きません。この音に効いていない可能性があります",
    "silent": "今の値で測れません（無音か、小さすぎます）。bounds に音があるか確かめてください",
    "step_too_coarse": "このパラメータの刻みが粗く、目標は隣り合う 2 つの値の間にあります",
    "max_renders": "回数の上限まで試しましたが、許容差に入りませんでした",
    "too_slow": "1 回の書き出しが長く、続けると時間がかかりすぎます。bounds を短くしてください",
}


def tune(
    tr: Transport,
    track: Any,
    param: Any,
    between: Any,
    *,
    fx: Any = None,
    target: Any = None,
    change: Any = None,
    measure_at: str = "master",
    bounds: Any = "project",
    tolerance: Any = None,
    max_renders: int = 8,
    normalized: bool = False,
    timeout: float = render_ops.DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """``param`` を ``between`` の中で動かし、測った数字を目標に合わせる。

    合わせられなければ**値は元のまま**で、``reached: false`` と理由・いちばん近かった値を返す。
    """
    if isinstance(track, bool) or not isinstance(track, (str, int)) or track == "":
        raise ValueError(f'track はトラック 1 本（名前 / guid / index）か "{MASTER}" で指定してください: {track!r}')
    metric, number, relative = _goal(target, change)
    if not isinstance(normalized, bool):
        raise TypeError("normalized は true / false で指定してください")
    if fx is None:
        if param != "volume":
            raise ValueError(
                f'fx を省いたときの param は "volume"（フェーダー）だけです: {param!r}。'
                "FX のパラメータなら fx も指定してください"
            )
    else:
        check_fx_spec(fx)
        if isinstance(fx, (list, tuple)):
            raise ValueError("fx は 1 つだけ指定してください")
        if isinstance(param, bool) or not isinstance(param, (str, int)) or param == "":
            raise ValueError(f"param はパラメータ名か index で指定してください: {param!r}")
        if isinstance(param, str) and param.strip().isdigit():
            param = int(param)  # set_fx のキーと同じく "9" は index
    ends = _between(between, fx, normalized)
    if measure_at not in ("master", "track"):
        raise ValueError(f'measure_at は "master" か "track" で指定してください: {measure_at!r}')
    if tolerance is None:
        tolerance = TOLERANCE[metric]
    elif not _finite(tolerance) or tolerance <= 0:
        raise ValueError(f"tolerance は 0 より大きい数値で指定してください: {tolerance!r}")
    if isinstance(max_renders, bool) or not isinstance(max_renders, int) or not (
        MIN_RENDERS <= max_renders <= MAX_RENDERS
    ):
        raise ValueError(f"max_renders は {MIN_RENDERS}〜{MAX_RENDERS} で指定してください: {max_renders!r}")
    render_ops._bounds_spec(bounds)

    master = isinstance(track, str) and track.strip() == MASTER
    spec: dict[str, Any] = {"master": master, "track": None if master else track, "fx": fx}
    plan = tr.call(
        build_chunk(_lua(_TARGET_LUA + _PLAN_LUA, spec, ENDS=ends, PARAM=param)), undo=None
    )
    if not master:
        spec["track"] = plan["guid"]
    if fx is not None:
        spec.update(fx=plan["fx_guid"], param_index=plan["param_index"], norm=plan["norm"])
    lo, hi = sorted(float(v) for v in plan["ends"])
    if lo == hi:
        raise ValueError(f"between の両端が、このパラメータでは同じ値になります: {between!r}")
    cur, orig = float(plan["x"]), plan["raw"]

    started = time.monotonic()
    tries: list[dict[str, Any]] = []
    order: list[float] = []
    raws: dict[float, float] = {}
    levels: list[dict[str, float | None]] = []
    warnings: list[str] = []

    with tempfile.TemporaryDirectory(prefix="reaper-mcp-tune-", ignore_cleanup_errors=True) as tmp:

        def probe(x: float | None) -> float:
            """位置 x（None なら今の値のまま）で書き出して測る。"""
            # 測定は（パス・時刻・大きさ）で覚えるので、毎回違う名前にする
            path = Path(tmp) / f"try{len(tries)}"
            hook = None if x is None else _lua(_TRY_LUA, spec, ORIG=orig, X=x)
            if measure_at == "track" and not master:
                got = render_ops.render(
                    tr, str(path), stems=[spec["track"]], name="try", bounds=bounds,
                    timeout=timeout, hook=hook,
                )
                file = got["files"][0]["file"]
            else:
                got = render_ops.render(tr, f"{path}.wav", bounds=bounds, timeout=timeout, hook=hook)
                file = got["file"]
            for w in got.get("warnings") or []:
                if w not in warnings:
                    warnings.append(w)
            level = _measure(tr, file, metric)
            Path(file).unlink(missing_ok=True)
            state = got.get("hook") or {"raw": orig, "value": plan["value"]}
            at = cur if x is None else x
            order.append(at)
            raws[at] = float(state["raw"])
            tries.append({"value": state["value"], "measured": level[metric]})
            levels.append(level)
            value = level[metric]
            return SILENT if value is None else float(value)

        def search() -> tuple[str | None, float | None, int | None]:
            """（理由, 目標, 決まった試行の番号）。届いたら理由は None。"""
            first = probe(None)
            if first == SILENT:
                return "silent", None, None
            goal = first + number if relative else number
            if abs(first - goal) <= tolerance + 1e-9:
                return None, goal, 0
            if (time.monotonic() - started) * (max_renders - 1) > TIME_BUDGET:
                return "too_slow", goal, None
            # 今の値が範囲の外なら、探す点には入れない（範囲の外の値を選ばないため）
            points = {cur: first} if lo <= cur <= hi else {}
            for x in (lo, hi):
                if x in points:
                    continue
                points[x] = probe(x)
                if abs(points[x] - goal) <= tolerance + 1e-9:
                    return None, goal, len(tries) - 1
            if max(abs(v - first) for v in points.values()) < NO_EFFECT:
                return "no_effect", goal, None
            step = 0
            while True:
                x = next_point(points, goal, cur, step)
                if x is None:
                    return "out_of_reach", goal, None
                if len(tries) >= max_renders:
                    return "max_renders", goal, None
                known = [raws[k] for k in points]
                points[x] = probe(x)
                if abs(points[x] - goal) <= tolerance + 1e-9:
                    return None, goal, len(tries) - 1
                # 書いた値が既に測った段に丸められたら、これ以上は細かくならない
                if raws[x] in known:
                    return "step_too_coarse", goal, None
                step += 1

        reason, goal, chosen = search()

    out: dict[str, Any] = {"reached": reason is None, "track": plan["track"]}
    if fx is not None:
        out["fx"] = plan["fx"]
    out["param"] = plan["param"]
    out["metric"] = metric
    if goal is not None:
        out["goal"] = round(goal, 2)

    if chosen is None:
        out["value"] = plan["value"]
        out["reason"], out["message"] = reason, _REASONS[reason or "max_renders"] + "。値は変えていません"
        measured = [t for t in tries if t["measured"] is not None]
        if goal is not None and measured:
            out["nearest"] = min(measured, key=lambda t: abs(t["measured"] - goal))
    else:
        after = plan["value"]
        if chosen:
            applied = tr.call(
                build_chunk(_lua(_TARGET_LUA + _APPLY_LUA, spec, ORIG=orig, X=order[chosen])),
                undo=f"MCP: tune {plan['track'] or 'track'} {plan['param']}",
            )
            after = applied["value"]
        out["changed"] = bool(chosen)
        out["value"] = {"before": plan["value"], "after": after}
        out["measured"] = {"before": tries[0]["measured"], "after": tries[chosen]["measured"]}
        out["also"] = {
            k: [levels[0][k], levels[chosen][k]] for k in ("lufs_i", "true_peak_dbtp") if k != metric
        }
        peak = levels[chosen]["true_peak_dbtp"]
        if peak is not None and peak > 0:
            warnings.append(f"合わせた後のトゥルーピークが {peak:+.1f} dBTP です（0 を超えています）")
    out["tries"] = tries
    out["renders"] = len(tries)
    out["seconds"] = round(time.monotonic() - started, 1)
    if warnings:
        out["warnings"] = warnings
    return out
