"""L2 ツール: オートメーション。"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

from ..ops import automation as automation_ops
from .registry import WRITE, ToolContext, tool

_POINTS_DESC = (
    "ポイントの配列。1 要素は "
    '{"at":"bar 5", "value":"-6dB", "shape":"linear"}。'
    "at は位置（\"bar 5\" / \"5.1.0\" / \"2:30\" / 秒）。"
    "**value は画面に出ている単位**で書く —— "
    'volume なら "-6dB"、pan なら -1.0〜1.0 / "L50" / "center"、'
    "mute なら true（ミュート）/ false（解除）、"
    'FX のパラメータなら set_fx と同じ表示値（"200Hz" / "-6dB" / true）。'
    "shape は省略可（linear / square / slow / fast_start / fast_end / bezier）。"
    f"1 回に書けるのは {automation_ops.MAX_POINTS} 個まで。"
)


@tool(annotations=WRITE, timeout="bulk")
def write_automation(
    ctx: ToolContext,
    track: Annotated[
        str | int | list[str | int],
        Field(description="書き込むトラック。名前 / guid / index / その配列"),
    ],
    points: Annotated[list[dict[str, Any]], Field(description=_POINTS_DESC)],
    envelope: Annotated[
        Literal["volume", "pan", "mute"] | dict[str, Any],
        Field(
            description="どのエンベロープに書くか。無ければ作られる。"
            'FX のパラメータは {"fx":"ReaEQ", "param":"freq_high_pass_5"}'
            "（名前の指し方は set_fx と同じ。表示値で書けないものは "
            '"normalized":true を足して 0.0〜1.0）。'
            'センドは {"send":"Reverb Bus", "param":"volume"}（volume / pan / mute）'
        ),
    ] = "volume",
    mode: Annotated[
        Literal["replace", "merge"],
        Field(
            description="replace=書く範囲の既存ポイントを消してから書く / "
            "merge=消さずに足す"
        ),
    ] = "replace",
    range: Annotated[  # noqa: A002 - 引数名としてはこれが最も読める
        list[str | float] | None,
        Field(
            description='replace で消す範囲 [開始, 終了]（例 ["bar 1", "bar 9"]）。'
            "省略すると points の最初〜最後だけを消す"
        ),
    ] = None,
) -> dict[str, Any]:
    """エンベロープにポイントを書く（複数トラックへの同じ書き込みは 1 回にまとめる）。

    「サビで 3dB 上げて」なら `track="Vox"`, `envelope="volume"`,
    `points=[{"at":"bar 33","value":"0dB"}, {"at":"bar 35","value":"+3dB"}]` を 1 回で送る。

    「サビでフィルターを開く」なら `envelope={"fx":"ReaEQ","param":"freq_high_pass_5"}`,
    `points=[{"at":"bar 31","value":"200Hz"}, {"at":"bar 33","value":"20Hz"}]`。

    **値は画面に出ている単位で指定する**（FX のパラメータと同じ規則）。
    エンベロープが無いトラックでは自動で作り、隠れていれば表示に戻す
    （見えないまま音だけ変わる状態を作らないため）。

    返り値の `points` は**入れた値ではなく入った値**を REAPER の表示のまま返す。
    `active: false` は「書けたが音には影響していない」（エンベロープが無効）という意味。
    `effective: false` は ReaEQ の帯域が無効で、書いても音が変わらないという意味。
    """
    return automation_ops.write_automation(
        ctx.transport, track, points, envelope=envelope, mode=mode, range=range
    )
