"""L2 ツール: 時間（トランスポートとマーカー）。"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

from ..ops import marker as marker_ops
from ..ops import time as time_ops
from .registry import DESTRUCTIVE, WRITE, ToolContext, tool

_POSITION = (
    '位置。"bar 5"（5 小節目の頭）/ "5.1.0"（小節.拍.tick、いずれも 1 始まり）'
    '/ "2:30"（分:秒）/ 12.5（秒）'
)


@tool(annotations=WRITE, timeout="write")
def transport(
    ctx: ToolContext,
    action: Annotated[
        Literal["play", "stop", "pause", "record"] | None,
        Field(description="再生・停止・一時停止・録音"),
    ] = None,
    position: Annotated[
        str | float | None, Field(description=f"編集カーソルを動かす先。{_POSITION}")
    ] = None,
    time_selection: Annotated[
        list[str | float] | None,
        Field(
            description="タイムセレクション（ループ範囲）を [開始, 終了] で指定する。"
            'どちらも位置（例 ["bar 5", "bar 9"]）。[0, 0] で解除'
        ),
    ] = None,
    loop: Annotated[
        bool | None, Field(description="ループ再生の on/off（範囲はタイムセレクション）")
    ] = None,
) -> dict[str, Any]:
    """再生・停止・録音、カーソル移動、タイムセレクション、ループをまとめて操作する。

    「5 小節目から 9 小節目をループ再生」なら
    `action="play", time_selection=["bar 5", "bar 9"], loop=true` を 1 回で送る。
    `position` を省いて `action="play"` すると範囲の先頭から再生する。

    小節・拍は画面表示と同じ 1 始まり。戻り値にも小節表記を付けて返す。
    """
    return time_ops.transport(
        ctx.transport,
        action=action,
        position=position,
        time_selection=time_selection,
        loop=loop,
    )


# 同じ引数で 2 回呼ぶとマーカーが 2 つできる。`transport` と違って冪等ではない。
@tool(annotations=DESTRUCTIVE, timeout="write")
def markers(
    ctx: ToolContext,
    action: Annotated[
        Literal["add", "remove", "regions_from_folders"],
        Field(
            description="マーカーを足すか消すか。regions_from_folders はフォルダ（親トラック）ごとに、"
            "中のアイテムの範囲でリージョンを作る"
        ),
    ],
    name: Annotated[
        str | None, Field(description="add のときのマーカー名（省略可）")
    ] = None,
    at: Annotated[
        str | float | None, Field(description=f"add のときの位置。{_POSITION}")
    ] = None,
    end: Annotated[
        str | float | None,
        Field(description="リージョンの終端**位置**。指定するとリージョンになる"),
    ] = None,
    length: Annotated[
        str | float | None,
        Field(
            description="リージョンの**長さ**（end の代わり）。"
            '"8 bars" / "2 beats" / "1/4" / 秒。指定するとリージョンになる'
        ),
    ] = None,
    target: Annotated[
        str | int | list[str | int] | None,
        Field(
            description="remove のときに消す対象。名前（部分一致可）／番号／その配列。"
            '番号はマーカーとリージョンで別々なので、衝突したら "marker 1" / "region 1" '
            "のように種別を付ける"
        ),
    ] = None,
    track: Annotated[
        str | int | list[str | int] | None,
        Field(
            description="regions_from_folders で対象にするフォルダの親トラック。"
            "省略すると一番外側のフォルダ全部"
        ),
    ] = None,
) -> dict[str, Any]:
    """マーカーやリージョンを追加・削除する。

    `end` か `length` を付けるとリージョンになる（付けなければマーカー）。
    一覧は返り値の `markers` と resource `reaper://project/state` で読めるので、
    見るだけならこのツールを呼ぶ必要はない。

    `regions_from_folders` は名前と色を親トラックに合わせる。同じ名前のリージョンがあれば
    範囲を直すだけなので、アイテムを動かしたあとに呼び直してよい。ミュートした分は数えない。
    続けて `render(regions=[...])` に渡せば、フォルダごとに書き出せる。
    """
    if action == "regions_from_folders":
        if any(value is not None for value in (name, at, end, length, target)):
            raise ValueError("regions_from_folders で指定できるのは track だけです")
        return marker_ops.regions_from_folders(ctx.transport, track)
    if track is not None:
        raise ValueError("track は regions_from_folders のときだけ指定できます")

    if action == "add":
        if at is None:
            raise ValueError('add には at が要ります（例: at="bar 5"）')
        if target is not None:
            raise ValueError("target は remove のときだけ指定できます")
        return marker_ops.add_marker(ctx.transport, name, at=at, end=end, length=length)

    if action == "remove":
        if target is None:
            raise ValueError(
                'remove には target が要ります（例: target="Verse" / target=1）'
            )
        if any(value is not None for value in (name, at, end, length)):
            raise ValueError("remove で指定できるのは target だけです")
        return marker_ops.remove_markers(ctx.transport, target)

    raise ValueError(f"action を解釈できません: {action!r}（\"add\" か \"remove\"）")


@tool(annotations=WRITE, timeout="write")
def set_tempo(
    ctx: ToolContext,
    bpm: Annotated[
        float | str | None,
        Field(description='BPM。数値か "140" / "90bpm"。省略可'),
    ] = None,
    time_sig: Annotated[
        str | list[int] | None,
        Field(description='拍子。"4/4" / "3/4" / "6/8" / [4, 4]。省略可'),
    ] = None,
    at: Annotated[
        str | float | None,
        Field(description=f"変える位置。省略すると曲の先頭。{_POSITION}"),
    ] = None,
    remove: Annotated[
        bool, Field(description="その位置のテンポ／拍子マーカーを消す。先頭は消せない")
    ] = False,
) -> dict[str, Any]:
    """テンポ（BPM）と拍子を変える（1 往復・1 undo）。

    `at` を省くと曲の先頭（プロジェクトの基本テンポ／拍子）。
    指定するとその位置にマーカーを置く。既にあれば上書きする。
    bpm と time_sig は 1 回でまとめてよい。

    途中変化の一覧は返り値と `get_project_state` の `tempo_map`。
    先頭のマーカーは消せない（`remove` は `at` 必須）。
    """
    return time_ops.set_tempo(
        ctx.transport, bpm=bpm, time_sig=time_sig, at=at, remove=remove
    )
