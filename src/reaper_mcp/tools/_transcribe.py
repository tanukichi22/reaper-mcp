"""L2 ツール: 参考曲の採譜。

``[transcribe]`` が入っていて、profile が compose / full のときだけ出る。
サーバは torch を import しない（``transcribe.jobs`` と ``cache`` だけ）。
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

from ..transcribe.jobs import analyze_song as _analyze_song
from ..transcribe.jobs import get_part as _get_part
from .registry import READ_ONLY, ToolContext, tool

_FILE_DESC = (
    "参考曲の音声ファイル。絶対パスか今の作業フォルダからの相対パス"
    '（wav / flac / mp3。例 "D:/ref/song.mp3"）'
)


@tool(annotations=READ_ONLY, timeout="read", requires="torch")
def analyze_song(
    ctx: ToolContext,
    file: Annotated[str, Field(description=_FILE_DESC)],
) -> dict[str, Any]:
    """参考曲から小節ごとのコード・セクション構成・メロディとベースの音符の**要約**を返す。

    キャッシュにあればすぐ要約を返す。無ければ採譜を**待たずに**始め、
    `{id, status: "running"}` を返す。同じ `file` でもう一度呼ぶと状態確認。
    終わっていれば要約。GPU なら数十秒、CPU だけなら数分かかることがある。

    要約の `sections` でサビに相当しそうな区間（energy が高い、vocals がある）を選び、
    中身は `get_part` で取る。キーとテンポは候補つき（`method` が analyze_audio と違う）。
    1 つに決め打ちしない。位置は参考曲の小節.拍.tick なので、テンポの違うプロジェクトにも移せる。
    """
    del ctx
    return _analyze_song(file)


@tool(annotations=READ_ONLY, timeout="read", requires="torch")
def get_part(
    ctx: ToolContext,
    id: Annotated[str, Field(description="analyze_song が返した id")],  # noqa: A002
    part: Annotated[
        Literal["melody", "bass", "chords"],
        Field(description='取り出すパート。"melody" / "bass" / "chords"'),
    ],
    bars: Annotated[
        str | None,
        Field(description='小節の範囲（両端を含む）。例 "17-24"。省略すると全部'),
    ] = None,
) -> dict[str, Any]:
    """採譜結果から指定した小節範囲のメロディ / ベース / コードを返す。

    メロディとベースの音符は `write_midi` と同じ形（`{"note","start","len"}`。
    start を省いたら直前の終端に続く）。コードは記号で、`len` は "1 bar" / "2 beats"。
    終わっていなければエラーになるので、先に analyze_song で status を確認する。
    """
    del ctx
    return _get_part(id, part, bars)
