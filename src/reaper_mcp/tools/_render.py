"""L2 ツール: レンダリング。

`--no-render` で落とせるツール（`registry.selected_tools` が
`timeout == "render"` で判定する）。
"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from ..ops import render as render_ops
from .registry import IRREVERSIBLE, ToolContext, tool


@tool(annotations=IRREVERSIBLE, timeout="render")
def render(
    ctx: ToolContext,
    output: Annotated[
        str,
        Field(
            description="書き出し先。絶対パス、またはプロジェクトフォルダからの相対パス"
            '（例 "D:/mix/song.wav" / "mix/song.wav"）。'
            "拡張子はプロジェクトのレンダ設定に従う"
        ),
    ],
    bounds: Annotated[
        str | list[str | float],
        Field(
            description='どこを書き出すか。"project"=プロジェクト全体 / '
            '"time_selection"=時間選択 / ["bar 1", "bar 9"] のような範囲'
        ),
    ] = "project",
    overwrite: Annotated[
        bool,
        Field(description="既に同じファイルがあるとき上書きするか（既定は false で止まる）"),
    ] = False,
    stems: Annotated[
        str | int | list[str | int] | None,
        Field(
            description="トラックごとに書き出す（名前 / guid / index / その配列）。"
            "フォルダトラックを指せば子を含めた和。output はフォルダになり、"
            "ファイル名は <トラック名>.wav"
        ),
    ] = None,
    through_master: Annotated[
        bool,
        Field(description="stems をマスターの FX を通して書く（既定 false = トラックの出力だけ）"),
    ] = False,
    regions: Annotated[
        str | list[str] | None,
        Field(
            description='リージョンごとに書き出す。"all" かリージョン名の配列。'
            "output はフォルダになり、ファイル名は <リージョン名>.wav"
            "（stems と両方なら <リージョン名>-<トラック名>.wav）。bounds とは同時に使えない"
        ),
    ] = None,
    measure: Annotated[
        bool | list[str],
        Field(
            description='書いたファイルを測る。true = ラウドネス（LUFS とトゥルーピーク）、'
            '["loudness", "spectrum"] で帯域も'
        ),
    ] = False,
    name: Annotated[
        str | None,
        Field(
            description='stems / regions のファイル名の付け方。"SE_$region" のように書く'
            "（$region / $track / $project。拡張子は書かない）"
        ),
    ] = None,
    limits: Annotated[
        dict[str, Any] | None,
        Field(
            description='測った値の許容範囲。{"true_peak_dbtp": -1, "lufs_i": [-18, -14]}'
            "（数値だけなら上限、[下限, 上限] で範囲。null で片側だけ）。"
            "lufs_i / lufs_s_max / lufs_m_max / true_peak_dbtp / seconds。measure は自動で付く"
        ),
    ] = None,
) -> dict[str, Any]:
    """プロジェクトを音声ファイルに書き出す。**undo では戻らない。**

    書き出している間、**REAPER の画面は止まる**（実測で 5 分の曲なら 2 秒前後、
    重いプラグインが多いと桁が変わる）。その間ほかの操作は待たされる。

    出力フォーマット（wav / mp3・ビット深度・サンプルレート）は
    **プロジェクトのレンダ設定をそのまま使う**。返り値に実際に書かれたものを載せる。

    既にファイルがある場合は `overwrite=true` が無いと止まる
    （REAPER 自身の上書き確認ダイアログが出ると、閉じるまで REAPER 全体が止まるため）。

    `stems` / `regions` で 1 回に複数のファイル（64 個まで）を書ける。名前の重なる
    トラックやリージョンがあると、何も書かずに止まる。ミュートしたトラックも無音で書かれる。
    `measure` を付けると返り値の各ファイルに `analysis`（LUFS・トゥルーピーク）が付き、
    0 dBTP を超えたファイルは `warnings` に出る（目標値はサーバでは決めない）。
    `limits` を渡すと各ファイルに `within_limits`（測れなければ null）が付き、外れたものが
    `warnings` に出る。範囲から外れてもファイルは書かれる。
    """
    return render_ops.render(
        ctx.transport,
        output,
        bounds=bounds,
        overwrite=overwrite,
        stems=stems,
        through_master=through_master,
        regions=regions,
        measure=measure,
        name=name,
        limits=limits,
        timeout=ctx.timeout("render"),
    )
