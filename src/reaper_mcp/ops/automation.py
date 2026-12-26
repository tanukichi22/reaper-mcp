"""L1 ops: オートメーション（エンベロープ）。

**値は画面に出ている単位でしか受けない。** 音量エンベロープはフェーダースケーリング
（``GetEnvelopeScalingMode`` = 1）なので、``D_VOL`` と同じ生の値を入れると
読み戻しは -150dB になる —— **音が消えるのに、呼び出しは成功する**
（実測）。FX のパラメータ（set_fx）と同じ規則をここでも敷く。

エンベロープが無いトラックには書けないので、無ければアクションで作る。
アクションは**選択トラックに効く**ので、prelude の ``with_only_selected`` が
選択を退避して必ず戻す。
"""

from __future__ import annotations

from typing import Any, NoReturn

from ..core.luagen import build_chunk, lua_literal
from ..core.units import (
    UnitError,
    parse_db,
    parse_envelope_shape,
    parse_fx_value,
    parse_pan,
    parse_position,
)
from ..transport.base import Transport
from .fx import _param_spec
from .track import check_track_spec

__all__ = ["write_automation", "ENVELOPES", "MODES", "MAX_POINTS"]

#: 書けるトラックのエンベロープ（センドも同じ 3 つ）。**増やすときは prelude の ENV_KINDS と対で足す。**
ENVELOPES = ("volume", "pan", "mute")

MODES = ("replace", "merge")

#: 1 回の呼び出しで書けるポイント数の上限。
#: `InsertEnvelopePoint` は MIDI ほど重くないが、返り値の表示値も同じ数だけ作るので
#: 1 往復 100ms の予算に収まる範囲で切る。
MAX_POINTS = 512

#: 返り値に載せるポイントの最大数（書いた範囲に既存のポイントが大量にあることがある）。
MAX_ROWS = 64

_POINT_FIELDS = ("at", "value", "shape")
_POINT_EXAMPLE = '{"at": "bar 5", "value": "-6dB"}'


def _fail(index: int, message: str) -> NoReturn:
    raise ValueError(f"points[{index}] {message}")


_TARGET_EXAMPLE = (
    '{"fx": "ReaEQ", "param": "freq_high_pass_5"} / {"send": "Reverb Bus", "param": "volume"}'
)


def _parse_target(envelope: Any) -> dict[str, Any]:
    """``envelope`` を ``{"kind": "track" | "fx" | "send", ...}`` にする。"""
    if isinstance(envelope, str) and envelope in ENVELOPES:
        return {"kind": "track", "param": envelope}
    if not isinstance(envelope, dict) or ("fx" in envelope) == ("send" in envelope):
        raise ValueError(
            f"envelope は {' / '.join(ENVELOPES)} か {_TARGET_EXAMPLE} のいずれかです: {envelope!r}"
        )
    kind = "fx" if "fx" in envelope else "send"
    known = ("fx", "param", "normalized") if kind == "fx" else ("send", "param")
    unknown = [str(k) for k in envelope if k not in known]
    if unknown:
        raise ValueError(
            f"envelope に知らないキーがあります: {', '.join(unknown)}（使えるのは {', '.join(known)}）"
        )
    where, param = envelope[kind], envelope.get("param")
    for name, value in ((kind, where), ("param", param)):
        if isinstance(value, bool) or not isinstance(value, (str, int)) or value == "":
            raise ValueError(f"envelope の {name} は名前か index で指定してください（{_TARGET_EXAMPLE}）")
    if kind == "send":
        if param not in ENVELOPES:
            raise ValueError(
                f"センドの param は {' / '.join(ENVELOPES)} のいずれかです: {param!r}"
            )
        return {"kind": "send", "send": where, "param": param}
    normalized = envelope.get("normalized", False)
    if not isinstance(normalized, bool):
        raise ValueError(f"normalized は true / false で指定してください: {normalized!r}")
    return {"kind": "fx", "fx": where, "param": _param_spec(param), "normalized": normalized}


def _parse_value(index: int, target: dict[str, Any], raw: Any) -> Any:
    """値を**表示の単位**で解釈する。内部値は受け付けない。"""
    if target["kind"] == "fx":
        try:
            return parse_fx_value(raw, normalized=target["normalized"])
        except UnitError as exc:
            _fail(index, f"の value を解釈できません: {exc}")
    envelope = target["param"]
    if envelope == "mute":
        if not isinstance(raw, bool):
            _fail(
                index,
                f"の value は true（ミュート）/ false（解除）で指定してください: {raw!r}",
            )
        return raw
    if isinstance(raw, bool):
        _fail(index, f"の value に真偽値は指定できません（{envelope} エンベロープ）")
    try:
        return parse_db(raw) if envelope == "volume" else parse_pan(raw)
    except UnitError as exc:
        _fail(index, f"の value を解釈できません: {exc}")


def _normalize_point(index: int, target: dict[str, Any], raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise TypeError(
            f"points[{index}] はオブジェクトで指定してください（例: {_POINT_EXAMPLE}）"
        )
    unknown = [str(k) for k in raw if k not in _POINT_FIELDS]
    if unknown:
        _fail(
            index,
            f"に知らないキーがあります: {', '.join(unknown)}"
            f"（使えるのは {', '.join(_POINT_FIELDS)}）",
        )
    if "at" not in raw:
        _fail(index, f"に at がありません（例: {_POINT_EXAMPLE}）")
    if "value" not in raw:
        _fail(index, f"に value がありません（例: {_POINT_EXAMPLE}）")

    try:
        at = parse_position(raw["at"])
    except UnitError as exc:
        _fail(index, f"の at を解釈できません: {exc}")

    point: dict[str, Any] = {"at": at, "value": _parse_value(index, target, raw["value"])}
    if "shape" in raw:
        try:
            point["shape"] = parse_envelope_shape(raw["shape"])
        except UnitError as exc:
            _fail(index, f"の shape を解釈できません: {exc}")
    return point


def write_automation(
    tr: Transport,
    track: Any,
    points: Any,
    *,
    envelope: str | dict[str, Any] = "volume",
    mode: str = "replace",
    range: Any = None,  # noqa: A002 - ツールの引数名として range が最も読める
) -> dict[str, Any]:
    """エンベロープにポイントを書く。複数トラックでも 1 往復・1 undo。

    ``mode="replace"``（既定）は書く範囲の既存ポイントを消してから書く。
    範囲を省略すると ``points`` の最初〜最後。``mode="merge"`` は消さずに足す。

    ``envelope`` に ``{"fx":, "param":}`` / ``{"send":, "param":}`` を渡すと、
    FX のパラメータ・センドのエンベロープに書く。FX の値は ``set_fx`` と同じ表示値。
    """
    check_track_spec(track)

    target = _parse_target(envelope)
    if mode not in MODES:
        raise ValueError(f"mode は {' / '.join(MODES)} のいずれかです: {mode!r}")

    if not isinstance(points, (list, tuple)) or not points:
        raise ValueError(
            f"points に書くポイントを 1 つ以上指定してください（例: [{_POINT_EXAMPLE}]）"
        )
    if len(points) > MAX_POINTS:
        raise ValueError(
            f"一度に書けるポイントは {MAX_POINTS} 個までです（{len(points)} 個が渡されました）。"
            "分けて呼んでください"
        )
    plan = [_normalize_point(i, target, raw) for i, raw in enumerate(points)]

    span = None
    if range is not None:
        if not isinstance(range, (list, tuple)) or len(range) != 2:
            raise ValueError(
                'range は [開始, 終了] の 2 つで指定してください（例: ["bar 1", "bar 9"]）'
            )
        if mode != "replace":
            raise ValueError('range は mode="replace" のときだけ使えます')
        span = [parse_position(range[0]), parse_position(range[1])]

    body = "\n".join(
        [
            f"local spec = {lua_literal(target)}",
            f"local mode = {lua_literal(mode)}",
            f"local points = {lua_literal(plan)}",
            f"local span = {lua_literal(span)}",
            f"local targets = resolve_tracks({lua_literal(track)})",
            "",
            "-- 位置はテンポマップ依存。トラックごとに変わらないので先に 1 回だけ解く",
            "local plan, from_t, to_t = {}, nil, nil",
            "for i, p in ipairs(points) do",
            "  local t = to_time(p.at)",
            "  plan[i] = { time = t, value = p.value, shape = p.shape }",
            "  if from_t == nil or t < from_t then from_t = t end",
            "  if to_t == nil or t > to_t then to_t = t end",
            "end",
            "if span ~= nil then",
            "  from_t, to_t = to_time(span[1]), to_time(span[2])",
            "  if to_t < from_t then from_t, to_t = to_t, from_t end",
            "end",
            "",
            # 先に全トラック分の対象と値を解く。途中のトラックで失敗して半端に書かないため
            "local jobs = {}",
            "for i, t in ipairs(targets) do",
            '  if spec.kind == "fx" then jobs[i] = ENVX.plan_fx(t.tr, spec, plan)',
            '  elseif spec.kind == "send" then jobs[i] = ENVX.plan_send(t.tr, spec, plan)',
            "  else jobs[i] = { points = plan, kind = spec.param, label = ENV_KINDS[spec.param].name } end",
            "end",
            "",
            "local out = arr({})",
            "for i, t in ipairs(targets) do",
            "  local job = jobs[i]",
            "  local env, created, shown",
            "  if job.open ~= nil then",
            "    env, created = job.open()",
            "    shown = ENVX.show(env) or created",
            "  else",
            "    env, created, shown = resolve_envelope(t.tr, job.kind)",
            "  end",
            "  write_env_points(env, job.kind, job.points, mode, from_t, to_t)",
            "  local act, vis = env_flags(env)",
            "  local row = {",
            "    track = track_name(t.tr), index = t.idx, envelope = job.label,",
            "    count = #plan, created = created, shown = shown,",
            "    -- ACT 0 は『書けたが音には影響していない』。set_fx の effective: false と同じ",
            "    active = act == 1, visible = vis == 1,",
            "    total_points = _R.CountEnvelopePoints(env),",
            f"    points = env_point_rows(env, from_t, to_t, {MAX_ROWS}),",
            "  }",
            "  for k, v in pairs(job.extra or {}) do row[k] = v end",
            "  out[#out + 1] = row",
            "end",
            "_R.UpdateArrange()",
            "return { tracks = out, count = #plan, envelope = jobs[1].label }",
        ]
    )

    count = len(track) if isinstance(track, (list, tuple)) else 1
    name = target["param"]
    if target["kind"] != "track":
        name = f"{target[target['kind']]} {name}"
    label = f"MCP: write {len(plan)} {name} points"
    return tr.call(build_chunk(body), undo=label + (f" x{count}" if count > 1 else ""))
