"""L1 ops: 再生・カーソル・タイムセレクション・テンポ。

``set_time_selection`` は独立させない。
「5 小節目から 9 小節目をループ再生」は範囲指定と再生が常に一緒に来るので、
分けると 2 往復になる。

テンポ／拍子は再生とは別概念なので ``transport`` には畳まない。
``set_tempo`` が BPM と拍子を 1 往復・1 undo で変える。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from ..core.luagen import build_chunk, lua_literal
from ..core.units import parse_bpm, parse_position, parse_time_sig
from ..transport.base import Transport

__all__ = ["transport", "set_tempo", "ACTIONS"]

#: 再生操作。Main_OnCommand のアクション ID ではなく専用 API を使う
#: （ID は環境やバージョンで揺れるが、これらは揺れない）。
ACTIONS = {
    "play": "_R.OnPlayButton()",
    "stop": "_R.OnStopButton()",
    "pause": "_R.OnPauseButton()",
    "record": "_R.CSurf_OnRecord()",
}


def transport(
    tr: Transport,
    *,
    action: str | None = None,
    position: float | str | None = None,
    time_selection: Sequence[float | str] | None = None,
    loop: bool | None = None,
) -> dict[str, Any]:
    """再生・停止・録音、カーソル移動、タイムセレクション、ループを 1 往復で行う。

    ``action="play"`` かつ ``time_selection`` を指定して ``position`` を省いた場合は、
    カーソルを範囲の先頭に置いてから再生する（「この範囲を再生して」の素直な意味）。

    **undo ブロックはタイムセレクションを変えたときだけ作る。**
    再生・停止・カーソル移動は「今どこを見ているか」であってプロジェクトの内容ではなく、
    ここで履歴を積むと「再生しただけで Ctrl+Z の意味が変わる」ことになる。
    """
    if action is not None and action not in ACTIONS:
        raise ValueError(
            f"action を解釈できません: {action!r}（{' / '.join(ACTIONS)} のどれか）"
        )
    if loop is not None and not isinstance(loop, bool):
        raise TypeError("loop は true / false で指定してください")
    if action is None and position is None and time_selection is None and loop is None:
        raise ValueError(
            "何も指定されていません"
            "（action / position / time_selection / loop のどれかが要ります）"
        )

    statements: list[str] = []

    if time_selection is not None:
        start, end = _span(time_selection)
        statements.append(
            f"local sel_start, sel_end = to_span({lua_literal(start)}, {lua_literal(end)}, nil)"
        )
        statements.append("_R.GetSet_LoopTimeRange(true, false, sel_start, sel_end, false)")

    if position is not None:
        # moveview / seekplay を立てる。再生中に呼ばれたらその場でシークする。
        statements.append(
            f"_R.SetEditCurPos(to_time({lua_literal(parse_position(position))}), true, true)"
        )
    elif time_selection is not None and action == "play":
        statements.append("_R.SetEditCurPos(sel_start, true, true)")

    if loop is not None:
        statements.append(f"_R.GetSetRepeat({1 if loop else 0})")

    if action is not None:
        statements.append(ACTIONS[action])

    body = "\n".join([*statements, "return transport_state()"])

    # タイムセレクションだけがプロジェクトの内容。他は undo の対象にしない。
    # ラベルにも再生やカーソル移動は書かない（履歴に "play" と出ても戻せない）。
    undo = None
    if time_selection is not None:
        undo = "MCP: set time selection" + (", loop" if loop is not None else "")
    return tr.call(build_chunk(body), undo=undo)


def _span(value: Sequence[float | str]) -> tuple[dict[str, Any], dict[str, Any]]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise TypeError(
            'time_selection は [開始, 終了] の 2 要素で指定してください（例 ["bar 5", "bar 9"]）'
        )
    if len(value) != 2:
        raise ValueError(
            "time_selection は [開始, 終了] の 2 要素で指定してください"
            f"（{len(value)} 個が渡されました）"
        )
    # どちらも**位置**。長さは受けない。
    return parse_position(value[0]), parse_position(value[1])


def set_tempo(
    tr: Transport,
    *,
    bpm: float | int | str | None = None,
    time_sig: str | Sequence[int] | None = None,
    at: float | str | None = None,
    remove: bool = False,
) -> dict[str, Any]:
    """プロジェクトのテンポ／拍子を変える。1 往復・1 undo。

    ``at`` を省くと曲の先頭。指定するとその位置のマーカーを足す／上書きする。
    位置は今のテンポマップで秒に直す。
    """
    if not isinstance(remove, bool):
        raise TypeError("remove は true / false で指定してください")

    parsed_bpm = parse_bpm(bpm) if bpm is not None else None
    parsed_sig = parse_time_sig(time_sig) if time_sig is not None else None
    at_spec = parse_position(at) if at is not None else None

    if remove:
        if at_spec is None:
            raise ValueError(
                '消すときは at が要ります（例: at="bar 9"）。'
                "曲の先頭は消せないので、bpm / time_sig で上書きしてください"
            )
        if parsed_bpm is not None or parsed_sig is not None:
            raise ValueError("remove と bpm / time_sig は同時に指定できません")
        body = "\n".join(
            [
                f"local t = to_time({lua_literal(at_spec)})",
                "if math.abs(t) < 1e-7 then",
                '  error("曲の先頭のテンポは消せません。bpm / time_sig を指定して変えてください", 0)',
                "end",
                "local idx = find_tempo_at(t)",
                "if idx == nil then",
                "  local all = list_tempo_map()",
                "  local names = {}",
                "  for _, m in ipairs(all) do names[#names + 1] = m.at end",
                '  local have = (#names > 0) and table.concat(names, ", ") or "(なし)"',
                '  error(string.format("その位置にテンポマーカーはありません（現在: %s）", have), 0)',
                "end",
                "if not _R.DeleteTempoTimeSigMarker(0, idx) then",
                '  error("テンポマーカーを消せませんでした", 0)',
                "end",
                "_R.UpdateTimeline()",
                "if _R.UpdateArrange then _R.UpdateArrange() end",
                "local sig_num, sig_den, start_bpm = _R.TimeMap_GetTimeSigAtTime(0, 0)",
                "return {",
                "  tempo = start_bpm,",
                "  time_sig = arr({ sig_num, sig_den }),",
                "  tempo_map = list_tempo_map(),",
                "  removed = { at = time_to_mbt(t) },",
                "}",
            ]
        )
        return tr.call(build_chunk(body), undo=f"MCP: remove tempo at {at}")

    if parsed_bpm is None and parsed_sig is None:
        raise ValueError(
            "何も指定されていません（bpm / time_sig / remove のどれかが要ります）"
        )

    ts_num, ts_den = parsed_sig if parsed_sig is not None else (None, None)
    body = "\n".join(
        [
            f"local at_spec = {lua_literal(at_spec)}",
            f"local bpm_in, ts_num, ts_den = {lua_literal(parsed_bpm)}, "
            f"{lua_literal(ts_num)}, {lua_literal(ts_den)}",
            "local t = (at_spec == nil) and 0.0 or to_time(at_spec)",
            "local at_start = math.abs(t) < 1e-7",
            "local idx = find_tempo_at(t)",
            "local cur_num, cur_den, cur_bpm = _R.TimeMap_GetTimeSigAtTime(0, t)",
            "local new_bpm, new_num, new_den",
            "if idx ~= nil then",
            "  local ok, timepos, _, _, old_bpm, old_num, old_den, linear = "
            "_R.GetTempoTimeSigMarker(0, idx)",
            '  if not ok then error("テンポマーカーを読めませんでした", 0) end',
            "  new_bpm = (bpm_in ~= nil) and bpm_in or old_bpm",
            "  if ts_num ~= nil then new_num, new_den = ts_num, ts_den",
            "  else new_num, new_den = old_num, old_den end",
            "  if not _R.SetTempoTimeSigMarker("
            "0, idx, timepos, -1, -1, new_bpm, new_num, new_den, linear) then",
            '    error("テンポを設定できませんでした", 0)',
            "  end",
            "else",
            "  new_bpm = (bpm_in ~= nil) and bpm_in or cur_bpm",
            "  if ts_num ~= nil then new_num, new_den = ts_num, ts_den",
            "  elseif at_start then new_num, new_den = cur_num, cur_den",
            "  else new_num, new_den = 0, 0 end",
            "  if not _R.SetTempoTimeSigMarker("
            "0, -1, t, -1, -1, new_bpm, new_num, new_den, false) then",
            '    error("テンポを設定できませんでした", 0)',
            "  end",
            "end",
            "_R.UpdateTimeline()",
            "if _R.UpdateArrange then _R.UpdateArrange() end",
            "local sig_num, sig_den, start_bpm = _R.TimeMap_GetTimeSigAtTime(0, 0)",
            "local changed = { at = time_to_mbt(t), bpm = new_bpm }",
            "if new_num ~= 0 and new_den ~= 0 then "
            "changed.time_sig = arr({ new_num, new_den }) end",
            "return {",
            "  tempo = start_bpm,",
            "  time_sig = arr({ sig_num, sig_den }),",
            "  tempo_map = list_tempo_map(),",
            "  changed = changed,",
            "}",
        ]
    )
    bits: list[str] = []
    if parsed_bpm is not None:
        bits.append(f"{parsed_bpm:g}")
    if parsed_sig is not None:
        bits.append(f"{parsed_sig[0]}/{parsed_sig[1]}")
    label = "MCP: set tempo " + ", ".join(bits)
    if at is not None:
        label += f" at {at}"
    return tr.call(build_chunk(body), undo=label)
