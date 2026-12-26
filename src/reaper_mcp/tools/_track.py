"""L2 ツール: トラック。"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from ..ops import template as template_ops
from ..ops import track as track_ops
from .registry import DESTRUCTIVE, WRITE, ToolContext, tool


@tool(annotations=WRITE, timeout="write")
def set_track(
    ctx: ToolContext,
    track: Annotated[
        str | int | list[str | int],
        Field(
            description='トラック名（部分一致可、例 "bass"）/ 返り値の guid（"{...}"）/ '
            "0 始まりのインデックス。"
            '配列にすると同じ変更を全部にまとめて適用する（例 ["gtr l", "gtr r"]）。'
            "同名のトラックを指し分けるときや、並べ替えをまたいで同じトラックを追うときは guid を使う"
        ),
    ],
    name: Annotated[str | None, Field(description="新しいトラック名（1 本のときのみ）")] = None,
    volume: Annotated[
        str | float | None,
        Field(description='音量。"-6dB" / "+3" / 0 のように dB で指定'),
    ] = None,
    pan: Annotated[
        str | float | None,
        Field(description='パン。-1.0〜1.0 / "L50" / "center" / "right"'),
    ] = None,
    mute: Annotated[bool | None, Field(description="ミュートの on/off")] = None,
    solo: Annotated[bool | None, Field(description="ソロの on/off")] = None,
    armed: Annotated[bool | None, Field(description="録音待機の on/off")] = None,
    selected: Annotated[bool | None, Field(description="選択状態の on/off")] = None,
    folder_children: Annotated[
        int | None,
        Field(
            description="このトラックをフォルダの親にし、**直後の n 本**を子にする（1 本のときのみ）。"
            "既にフォルダなら組み直す。0 でフォルダを解く（子は 1 段上がる）。"
            "子にするのは並び順で直後のトラックだけ（add_track の at で親の直後に作るとよい）。"
            "別のフォルダの途中で切れる指定はエラーになり、何も変えない"
        ),
    ] = None,
    relative: Annotated[
        bool,
        Field(
            description="true なら volume / pan を現在値からの増減として扱う"
            '（volume="-6dB" が「6dB 下げる」になる）'
        ),
    ] = False,
    freeze: Annotated[
        bool | None,
        Field(
            description="true でフリーズ（FX ごと書き出して負荷を下げる）、false で解除。"
            "他の属性とは併用できない。書き出しなので時間がかかり、その間 REAPER の画面は止まる"
        ),
    ] = None,
) -> dict[str, Any]:
    """トラックの属性をまとめて変更する。指定しなかった属性は変更しない。

    複数の属性も複数のトラックも 1 回にまとめてよい（1 往復・1 undo になる）。
    変更後の各トラックの状態を `tracks` に返す。

    フリーズ中のトラックには `frozen: true` が付き、FX は外れて見える（解除すると元に戻る）。
    中の FX やアイテムを変えたいときは、先に freeze=false で解く。
    """
    if freeze is not None:
        others = (name, volume, pan, mute, solo, armed, selected, folder_children)
        if relative or any(value is not None for value in others):
            raise ValueError("freeze は他の属性と一緒に指定できません。2 回に分けて呼んでください")
        return track_ops.freeze_tracks(ctx.transport, track, freeze)
    kwargs: dict[str, Any] = {}
    for key, value in (
        ("name", name),
        ("volume", volume),
        ("pan", pan),
        ("mute", mute),
        ("solo", solo),
        ("armed", armed),
        ("selected", selected),
        ("folder_children", folder_children),
    ):
        if value is not None:
            kwargs[key] = value
    return track_ops.set_track(ctx.transport, track, relative=relative, **kwargs)


@tool(annotations=DESTRUCTIVE, timeout="write")
def add_track(
    ctx: ToolContext,
    name: Annotated[
        str | list[str] | None,
        Field(
            description="トラック名。配列ならその数だけ作る。"
            'count と併用すると "Drum 1" … "Drum 4" と連番になる'
        ),
    ] = None,
    at: Annotated[
        int | None,
        Field(description="挿入位置（0 始まり）。省略すると末尾に足す"),
    ] = None,
    count: Annotated[int, Field(description="作る本数。name が配列のときは無視される")] = 1,
    folder: Annotated[
        bool,
        Field(description="true なら作ったトラックを 1 つのフォルダにまとめる（2 本以上のとき）"),
    ] = False,
    template: Annotated[
        str | None,
        Field(
            description="保存済みのトラックテンプレートから作る。名前は find_fx の templates にある。"
            "name を渡すと中のトラックに順に付ける（本数を合わせる）。count / folder とは併用できない"
        ),
    ] = None,
) -> dict[str, Any]:
    """トラックを新しく作る。

    複数本をまとめて作ってよい（1 往復・1 undo）。作成後の状態を `tracks` に返す。
    既にある名前は拒否し、エラーで既存トラックの index と guid を返す。
    バスなどが既にあるなら作り直さず、それをそのまま使うこと。
    """
    if template is not None:
        if count != 1 or folder:
            raise ValueError("template は count / folder と一緒に指定できません")
        return template_ops.add_from_template(ctx.transport, template, name, at=at)
    return track_ops.add_track(ctx.transport, name, at=at, count=count, folder=folder)


@tool(annotations=DESTRUCTIVE, timeout="write")
def delete_track(
    ctx: ToolContext,
    track: Annotated[
        str | int | list[str | int],
        Field(description="消すトラック。名前（部分一致可）／guid／インデックス／その配列"),
    ],
) -> dict[str, Any]:
    """トラックを消す。中のアイテムごと消える。

    複数本をまとめて消してよい（1 往復・1 undo なので Ctrl+Z 一回で全部戻る）。
    消したトラックの内容を `deleted` に返す。
    """
    return track_ops.delete_track(ctx.transport, track)


@tool(annotations=WRITE, timeout="write")
def route(
    ctx: ToolContext,
    src: Annotated[
        str | int | list[str | int],
        Field(description="送り元のトラック。名前／guid／index。配列でまとめて指定してよい"),
    ],
    dest: Annotated[
        str | int, Field(description="送り先のトラック（1 つだけ）。名前／guid／index")
    ],
    volume: Annotated[
        str | float | None, Field(description='センド量。"-6dB" のように dB で指定')
    ] = None,
    pan: Annotated[str | float | None, Field(description='センドのパン。"L50" / 0 など')] = None,
    mode: Annotated[
        str | None,
        Field(description='"post-fader"（既定）/ "pre-fx" / "post-fx"'),
    ] = None,
    midi_only: Annotated[
        bool | None,
        Field(description="true ならオーディオを送らず MIDI だけ送る"),
    ] = None,
    sidechain: Annotated[
        bool | str | None,
        Field(
            description='サイドチェインとして送り先の 3/4ch へ送る（true / "3/4"）。'
            '"5/6" など別の位置も可。false で普通のセンド（1/2ch）に戻す'
        ),
    ] = None,
    src_channels: Annotated[
        str | None,
        Field(description='送り元のどのチャンネルを送るか。"3/4" のような 2ch か "3" で 1ch。既定は 1/2'),
    ] = None,
    dst_channels: Annotated[
        str | None,
        Field(
            description='送り先のどのチャンネルに入れるか。書き方は src_channels と同じ。'
            "サイドチェインなら sidechain を使う"
        ),
    ] = None,
    remove: Annotated[bool, Field(description="true ならセンドを外す")] = False,
) -> dict[str, Any]:
    """トラック間のセンド（send）を張る・設定を変える・外す。

    同じ宛先へのセンドが既にあれば作り直さず設定だけ変えるので、繰り返し呼んでも重複しない。

    `sidechain=true` で「キックでベースをダッキング」のようなサイドチェインを張る。
    送り先のチャンネル数が足りなければ増やし、新しく張るときの mode は post-fx（プリフェーダー）。
    返り値の `sidechain.effective` が false なら**張れても効いていない**
    （コンプの検出入力がメインのまま、またはコンプがまだ無い）。直し方は `hint` にある。
    検出入力は勝手に切り替えない。

    `src_channels` / `dst_channels` はマルチアウト音源のパラ出しなどに使う。トラックの
    チャンネル数が足りなければ増やし、`channels_raised` に返す。
    """
    kwargs: dict[str, Any] = {}
    for key, value in (
        ("volume", volume),
        ("pan", pan),
        ("mode", mode),
        ("midi_only", midi_only),
        ("sidechain", sidechain),
        ("src_channels", src_channels),
        ("dst_channels", dst_channels),
    ):
        if value is not None:
            kwargs[key] = value
    return track_ops.route(ctx.transport, src, dest, remove=remove, **kwargs)
