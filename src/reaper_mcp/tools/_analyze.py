"""L2 ツール: 音声の解析。

測る 5 項目は「同じファイルを読んで数字を返す」という同じ概念なので 1 本に畳む。
分けると参考曲の比較で呼び出しが 5 倍になる。

レンダは畳まない。``render`` は唯一ファイルを書き、唯一 UI を止めるツールとして閉じてあり、
読み取り専用のツールが裏でレンダすると ``--no-render`` をすり抜ける。
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

from ..ops import analyze as analyze_ops
from .registry import READ_ONLY, ToolContext, tool

_SOURCE_DESC = (
    '測るもの。音声ファイルのパス（絶対パスかプロジェクトからの相対パス。例 "D:/ref/song.mp3"）か、'
    'list_items が返すアイテムの guid（"{...}"）'
)


@tool(annotations=READ_ONLY, timeout="analyze")
def analyze_audio(
    ctx: ToolContext,
    source: Annotated[str, Field(description=_SOURCE_DESC)],
    compare: Annotated[
        str | None,
        Field(description="比べる相手（source と同じ形）。渡すと両方を測り、差を diff で返す"),
    ] = None,
    measure: Annotated[
        list[Literal["loudness", "spectrum", "tempo", "key"]] | None,
        Field(description="測る項目。省略すると全部（入っているパッケージで測れないものは skipped に入る）"),
    ] = None,
    range: Annotated[  # noqa: A002 - LLM から見える名前を優先する
        str | list[str | float] | None,
        Field(
            description='source の中の測る区間。"0:30-1:00" / [30, 60]（秒）。'
            "アイテムならアイテムの頭からの時間。compare 側には当てない"
        ),
    ] = None,
    sections: Annotated[
        float | str | None,
        Field(
            description="区間の長さ（秒、5 以上）。渡すと loudness.sections に区間ごとの LUFS-I を並べて返す"
            "（無音の区間は null）"
        ),
    ] = None,
) -> dict[str, Any]:
    """音声のラウドネス・トゥルーピーク・帯域のバランス・テンポ・キーを数字で返す。**読むだけ**。

    - `loudness`: LUFS-I / LUFS-S max / LUFS-M max / トゥルーピーク（dBTP）。REAPER が測るので、
      その間 **REAPER の画面が止まる**（5 分の wav で 1〜2 秒、mp3 はその倍ほど）。
      無音やゲート（-70 LUFS）より小さい音は null になる（0 LUFS ではない）
    - `spectrum.bands_db`: 全帯域の合計を 0 dB としたときの 7 帯域（音量差を除いたバランス）。
      `tilt_db_per_oct` は全体の傾き（ピンクノイズで -3。大きいほど明るい）
    - `tempo`: 倍と半分を区別できないので、`candidates` に遅い順に 2 つ（例 70 と 140）を返し
      `double_or_half: true` を付ける。どちらが正しいかは返り値からは決まらない。
      `confidence` は周期のはっきりさで、倍・半分のどちらかではない
    - `key`: 上位 3 候補と相関。平行調・5 度・同主調を取り違えやすく、`confidence: low` は候補が割れている

    `compare` を渡すと `{"source", "compare", "diff"}` を返す。`diff` は **source − compare**
    （`bands_db` は帯域ごとの差、`key_match` は same / relative（平行調）/ parallel（同主調）/ different、
    `tempo_match` は倍・半分を含めて 3% 以内で重なるか）。

    アイテムを渡すと、元のファイルのうち**アイテムに見えている区間**を測る。
    アイテムやトラックの音量・FX は含まない（聴こえている音を測るなら、書き出したファイルを渡す）。
    再生速度が 1 でないアイテム・MIDI アイテムは止まる。

    測れなかった項目は `skipped` に理由付きで入る（m4a は帯域・テンポ・キーを読めない、など）。
    同じファイルの 2 回目からは覚えた結果を返す（ファイルを書き換えれば測り直す）。
    """
    return analyze_ops.analyze_audio(
        ctx.transport,
        source,
        compare=compare,
        measure=measure,
        range=range,
        sections=sections,
        timeout=ctx.timeout("analyze"),
    )
