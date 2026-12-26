"""MIX 用ツール。解析は読み取り専用で、書き込むのは tune だけ。"""
from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from ..ops import mix as mix_ops
from ..ops import tune as tune_ops
from .registry import READ_ONLY, WRITE, ToolContext, tool

_FILE = "音声ファイルの絶対パスまたはプロジェクト相対パス。FX 込みなら render 済みのステム"
_SOURCE_DESC = _FILE + "、またはアイテム GUID（元音源の該当区間）"


@tool(annotations=READ_ONLY, timeout="analyze")
def analyze_track(
    ctx: ToolContext,
    source: Annotated[str, Field(description=_SOURCE_DESC)],
    range: Annotated[  # noqa: A002
        str | list[str | float] | None,
        Field(description='測る区間。"0:30-1:00" / [30, 60]（秒・アイテムなら頭から）'),
    ] = None,
) -> dict[str, Any]:
    """トラック／ステム 1 本の帯域ごとのレベル・ピーク・最少を返す。**読むだけ**。

    `band_dynamics.bands` に 7 帯域（sub 〜 air）の `mean_db` / `peak_db` / `min_db` が並ぶ。
    値を帯域で横に比べると「このトラックはどこに厚みがあるか」、`peak−min` で揺れの幅が分かる。
    左右のパワーを平均する。dynamics にピーク・RMS・クレスト・音量変動も返す。
    """
    from ..ops.analyze import parse_range

    return mix_ops.analyze_track(ctx.transport, source, range=parse_range(range))


@tool(annotations=READ_ONLY, timeout="analyze")
def analyze_masking(
    ctx: ToolContext,
    source_a: Annotated[str, Field(description=_FILE + "（どちらか一方）")],
    source_b: Annotated[str, Field(description=_FILE + "（もう一方）")],
    range: Annotated[  # noqa: A002
        str | list[str | float] | None,
        Field(description='測る区間。"0:30-1:00" / [30, 60]（秒）。両方に当たる'),
    ] = None,
    threshold_db: Annotated[
        float,
        Field(description="判定レベルの絶対値。45 なら -45 dBFS 以上"),
    ] = 45.0,
) -> dict[str, Any]:
    """2 音源の**同じ時刻**で鳴っている周波数帯のかぶり（マスキング候補）を返す。**読むだけ**。

    `overlap` に時間ビン（0.1 秒）ごとの、両方が `-threshold_db` dB 以上鳴っている帯域と
    それぞれのレベルを返す。キックとベースが低域で当たる、などの衝突を時間付きで探す。
    同じ位置から書き出した同一サンプルレートのステムを使う。詳細は先頭100件。
    """
    from ..ops.analyze import parse_range

    return mix_ops.analyze_masking(
        ctx.transport, source_a, source_b, range=parse_range(range), threshold_db=threshold_db
    )


@tool(annotations=READ_ONLY, timeout="analyze")
def analyze_stereo(
    ctx: ToolContext,
    source: Annotated[str, Field(description=_SOURCE_DESC)],
    range: Annotated[  # noqa: A002
        str | list[str | float] | None,
        Field(description='測る区間。"0:30-1:00" / [30, 60]（秒）'),
    ] = None,
) -> dict[str, Any]:
    """ステレオの幅・左右相関・モノラル互換を返す。**読むだけ**。

    - `width_ratio`: 0〜1。1 に近いほど左右に広がる（Side が強い）。モノラルは 0
    - `correlation`: +1（完全に同じ＝モノラル／中央）〜 -1（完全逆相）。0 は無相関
    - `mono_compatibility`: 0〜1。モノラルに落としたとき残る音の割合。1 は無劣化、
      逆相に近いほど小さく、0 は完全に打ち消される（低音をワイドにしすぎるとこれが落ちる）

    `mid_db` / `side_db` は M/S それぞれのエネルギー（dB）。モノラル入力は相関 1・幅 0 で返す。
    """
    from ..ops.analyze import parse_range

    return mix_ops.analyze_stereo(ctx.transport, source, range=parse_range(range))


@tool(annotations=READ_ONLY, timeout="analyze")
def analyze_dynamics(
    ctx: ToolContext,
    source: Annotated[str, Field(description=_SOURCE_DESC)],
    range: Annotated[  # noqa: A002
        str | list[str | float] | None,
        Field(description='測る区間。"0:30-1:00" / [30, 60]（秒）'),
    ] = None,
) -> dict[str, Any]:
    """ピーク・RMS・クレストファクター・ダイナミックスプレッドを返す。**読むだけ**。

    - `peak_dbfs` / `rms_dbfs`: 絶対値で最大／二乗平均（dBFS）
    - `crest_factor_db`: ピークと RMS の差。大きいほどピークが尖る（ドラム系で大きく、
      潰れたコンプやサチュレーションで小さくなる）
    - `dynamic_spread_db`: 1 秒ごとの RMS の最大と最小の広がり。曲の中で音量がどう動くか
    - `silent`: 無音かどうか（true なら上記の数字は意味を持たない）
    """
    from ..ops.analyze import parse_range

    return mix_ops.analyze_dynamics(ctx.transport, source, range=parse_range(range))


@tool(annotations=READ_ONLY, timeout="analyze")
def detect_clipping(
    ctx: ToolContext,
    source: Annotated[str, Field(description=_SOURCE_DESC)],
    range: Annotated[  # noqa: A002
        str | list[str | float] | None,
        Field(description='測る区間。"0:30-1:00" / [30, 60]（秒）'),
    ] = None,
    threshold: Annotated[
        float,
        Field(description="ここ以上（絶対値、0〜1）をクリップ扱いにする。既定 0.999（-0.009 dBFS）"),
    ] = 0.999,
    min_run: Annotated[
        int, Field(description="この連続サンプル数以上の張り付きだけを数える。既定 1")
    ] = 1,
) -> dict[str, Any]:
    """0 dBFS に張り付く可能性のあるサンプルの区間と数を返す。**読むだけ**。

    `regions` に `start` / `end`（秒）・`samples`（連続サンプル数）・`peak` が並ぶ。
    `count` / `total_samples` / `total_seconds` で総量が分かる。
    `min_run` を上げると、1 サンプルだけの瞬時を無視して連続した候補だけに絞れる。
    """
    from ..ops.analyze import parse_range

    return mix_ops.detect_clipping(
        ctx.transport,
        source,
        range=parse_range(range),
        threshold=threshold,
        min_run=min_run,
    )

@tool(annotations=WRITE, timeout="render")
def tune(
    ctx: ToolContext,
    track: Annotated[
        str | int,
        Field(description='動かすトラック 1 本（名前 / guid / index）。"MASTER" でマスター'),
    ],
    param: Annotated[
        str | int,
        Field(description='動かすパラメータ。set_fx と同じ指し方。fx を省くなら "volume"（フェーダー）'),
    ],
    between: Annotated[
        list[str | float],
        Field(description='動かしてよい範囲 [端, 端]。表示値で（例 ["-12dB", "0dB"]）。この外の値にはしない'),
    ],
    fx: Annotated[
        str | int | None,
        Field(description="FX（名前 / guid / index）。省くとトラックのフェーダー"),
    ] = None,
    target: Annotated[
        dict[str, float] | None,
        Field(
            description='測った値をこの数にする。{"lufs_i": -16} のように 1 項目。'
            "lufs_i / lufs_s_max / lufs_m_max / true_peak_dbtp か、帯域 "
            "sub / low / low_mid / mid / high_mid / presence / air（dBFS）"
        ),
    ] = None,
    change: Annotated[
        dict[str, float] | None,
        Field(description='今の測った値からこれだけ動かす。{"low": -3} = 低域を 3dB 下げる。項目は target と同じ'),
    ] = None,
    measure_at: Annotated[
        str,
        Field(description='どこで測るか。"master"=全体 / "track"=そのトラックだけ'),
    ] = "master",
    bounds: Annotated[
        str | list[str | float],
        Field(description='測る範囲。"project" / "time_selection" / ["bar 17", "bar 25"]。短いほど速い'),
    ] = "project",
    tolerance: Annotated[
        float | None,
        Field(description="許容差（dB）。省略時は LUFS 0.3 / トゥルーピーク 0.2 / 帯域 0.5"),
    ] = None,
    max_renders: Annotated[int, Field(description="測る回数の上限（3〜12）")] = 8,
    normalized: Annotated[bool, Field(description="between を 0.0〜1.0 の内部値で指定する")] = False,
) -> dict[str, Any]:
    """1 つのパラメータを、測りながら目標の数字に合わせる。**undo 1 回で戻る。**

    値を変えて測ることを自動で繰り返し、決まった値だけを書く。測っている間は、
    1 回ごとに REAPER の画面が 1 秒ほど止まる（範囲が長いほど延びる）。

    届かなければ**値は元のまま**で、`reached: false` と `reason`、いちばん近かった `nearest` を返す。
    `tries` は試した値と測った値の全部、`also` は狙っていない数字の前後。
    オートメーションのあるパラメータと on/off は合わせられない。
    """
    return tune_ops.tune(
        ctx.transport, track, param, between, fx=fx, target=target, change=change,
        measure_at=measure_at, bounds=bounds, tolerance=tolerance, max_renders=max_renders,
        normalized=normalized, timeout=ctx.timeout("render"),
    )
