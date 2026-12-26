"""L2 ツール: メディアアイテム。"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

from ..ops import item as item_ops
from ..ops import manifest as manifest_ops
from .registry import DESTRUCTIVE, READ_ONLY, WRITE, ToolContext, tool

_ITEM_DESC = (
    'アイテムの指定。list_items が返す guid（"{...}"、トラック無しでも指せる）/ '
    'トラック内の 0 始まり index / "selected"（REAPER 上で選択中のもの）/ その配列。'
    "省略して track だけを指定すると**そのトラックのアイテム全部**が対象になる"
)

_TRACK_DESC = 'トラック。名前（部分一致可、例 "bass"）/ guid / 0 始まり index / その配列'

_FADE_DESC = (
    'フェードの長さ。"1 bar" / "1/4" / 0.5（秒）。0 でフェード無し。'
    "アイテムより長い指定は**アイテムの長さに丸めて**適用し、"
    "丸めたことを返り値の clamped に入れて返す"
)

_NOTES_DESC = (
    "アイテムのメモ（REAPER の Item notes。空アイテムでは本体に文字として表示される）"
)

_SHAPE_DESC = (
    "フェードの形。REAPER の 0〜6 の番号で指定する"
    "（REAPER 自身が形に名前を持っていないので番号で指す。linear だけ名前で書ける）"
)


@tool(annotations=READ_ONLY, timeout="read")
def list_items(
    ctx: ToolContext,
    track: Annotated[
        str | int | list[str | int] | None,
        Field(description=_TRACK_DESC + "。省略するとプロジェクト全体から探す"),
    ] = None,
    item: Annotated[str | int | list[str | int] | None, Field(description=_ITEM_DESC)] = None,
    range: Annotated[  # noqa: A002 - LLM から見える名前を優先する
        list[str | float] | None,
        Field(
            description='[開始, 終了] の 2 要素（例 ["bar 5", "bar 9"]）。'
            "**どちらも位置**。この範囲に重なるアイテムを返す（またぐものも返る）"
        ),
    ] = None,
    kind: Annotated[
        Literal["audio", "midi", "empty"] | None,
        Field(description="種別で絞る。empty は take の無い空アイテム"),
    ] = None,
    name: Annotated[
        str | None,
        Field(description="take 名・ソースのファイル名・メモに対する部分一致（大小は問わない）"),
    ] = None,
    selected: Annotated[
        bool, Field(description="true なら REAPER 上で選択中のアイテムだけ")
    ] = False,
    limit: Annotated[
        int, Field(description="返す最大件数（1〜1000）。超えたぶんは切る", ge=1, le=1000)
    ] = item_ops.DEFAULT_LIMIT,
) -> dict[str, Any]:
    """メディアアイテムを絞り込んで一覧する。

    各アイテムの `guid` はそのまま `edit_item` / `read_midi` に渡せる安定した取っ手で、
    並べ替えや編集をまたいでも変わらない（index はずれる）。

    返り値は**位置と正体を常に出し、それ以外は既定値と違うときだけ**出す。
    `mute` / `loop` / `offset` / `playrate` などが無いのは「既定のまま」という意味。
    `missing: true` はソースのファイルが見つからない（画面では赤い）アイテム。
    `notes` はメモがあるときだけ付く。

    条件に合ったものが `limit` を超えたときは `truncated: true` と `total`（総数）が付く。
    """
    return item_ops.list_items(
        ctx.transport,
        track,
        item=item,
        range=range,
        kind=kind,
        name=name,
        selected=selected,
        limit=limit,
    )


@tool(annotations=DESTRUCTIVE, timeout="bulk")
def add_item(
    ctx: ToolContext,
    track: Annotated[str | int | list[str | int], Field(description=_TRACK_DESC)],
    file: Annotated[
        str | list[str] | None,
        Field(
            description="音声ファイルのパス。絶対パスか、プロジェクトフォルダからの相対パス。"
            "wav / aiff / mp3 / flac / ogg / mid など REAPER が読める形式。"
            "**配列にすると at から順に隙間なく並べる**（1 往復・1 undo）。"
            "**省くと空アイテム**（音の無い、メモを書く札）を作る。そのときは length が要る"
        ),
    ] = None,
    at: Annotated[
        str | float | None,
        Field(
            description='置く位置。"bar 5" / "5.1.0"（小節.拍.tick、1 始まり）/ "2:30" / 秒。'
            "省略すると編集カーソルの位置（get_project_state の cursor）"
        ),
    ] = None,
    length: Annotated[
        str | float | list[str | float] | None,
        Field(
            description='アイテムの長さ。"8 bars" / "1/4" / 秒。'
            "省略するとソースの長さそのまま。"
            "ソースより長くすると後ろは無音になる（loop=true なら繰り返す）。"
            "空アイテムで notes を配列にしたときは、同じ数の配列にして 1 つずつ長さを変えられる"
        ),
    ] = None,
    offset: Annotated[
        str | float | None,
        Field(description="ソースのどこから鳴らすか（頭を切る長さ）。既定は先頭から"),
    ] = None,
    loop: Annotated[
        bool | None,
        Field(
            description="true なら length がソースより長いぶんを繰り返す"
            "（ドラムループを 8 小節敷き詰める、など）。既定は繰り返さない"
        ),
    ] = None,
    name: Annotated[
        str | None,
        Field(description="take 名。省略するとファイル名が表示される"),
    ] = None,
    notes: Annotated[
        str | list[str] | None,
        Field(description=_NOTES_DESC + "。**file を省いて配列にすると、1 つずつ別の空アイテムにして"
              " at から隙間なく並べる**（コード進行を 1 小節ずつ書く、など）"),
    ] = None,
    gain: Annotated[
        str | float | None, Field(description='アイテムの音量。"-6dB" のように dB で指定')
    ] = None,
    fade_in: Annotated[str | float | None, Field(description=_FADE_DESC)] = None,
    fade_out: Annotated[str | float | None, Field(description=_FADE_DESC)] = None,
    fade_in_shape: Annotated[int | str | None, Field(description=_SHAPE_DESC)] = None,
    fade_out_shape: Annotated[int | str | None, Field(description=_SHAPE_DESC)] = None,
    mute: Annotated[bool | None, Field(description="ミュートの on/off")] = None,
    playrate: Annotated[
        float | None,
        Field(description="再生速度（2.0 で倍速）。**アイテムの長さは追従しない**"),
    ] = None,
    pitch: Annotated[
        float | None, Field(description="ピッチ（半音、-48〜48）")
    ] = None,
    preserve_pitch: Annotated[
        bool | None, Field(description="速度を変えてもピッチを保つか（既定 on）")
    ] = None,
    selected: Annotated[bool | None, Field(description="選択状態の on/off")] = None,
    snap_offset: Annotated[
        str | float | None, Field(description="スナップ位置（アイテム先頭からの長さ）")
    ] = None,
) -> dict[str, Any]:
    """音声ファイルをトラックに置く（フェードや音量までまとめて 1 往復・1 undo）。

    `file` を配列にすると `at` から順に隙間なく並ぶ。
    `track` を配列にすると同じファイルを複数トラックに置ける。

    `file` を省くと音の無い**空アイテム**を作る（コード名や歌詞などのメモを貼る札）。
    `notes=["Em", "C", "D"]`, `length="1 bar"` なら 1 小節ずつ 3 個並ぶ。
    空アイテムにはテイクが無いので name / offset / playrate / pitch は付けられない。
    17 個以上まとめて作ると `compact: true` が付き、各行は guid・位置・メモ
    （重なりがあれば overlaps）だけになる。詳しく見るなら list_items を使う。

    ファイルが見つからないときは、探した場所とそのフォルダにあるファイル名が
    エラーで返るので、名前を直して呼び直せばよい。
    **1 つでも解決できなければ 1 つも置かない**（途中まで置かれた状態は残らない）。

    返り値の `tail_silence` は「長さがソースより長くて無音になった秒数」、
    `repeats` は loop=true のときの繰り返し回数、`overlaps` は重なった既存アイテムの guid。
    音の重なりは止めないが、**同じ位置に同じファイル**を置こうとしたときだけ拒否する。
    """
    kwargs = {
        key: value
        for key, value in (
            ("offset", offset),
            ("loop", loop),
            ("name", name),
            ("notes", notes),
            ("gain", gain),
            ("fade_in", fade_in),
            ("fade_out", fade_out),
            ("fade_in_shape", fade_in_shape),
            ("fade_out_shape", fade_out_shape),
            ("mute", mute),
            ("playrate", playrate),
            ("pitch", pitch),
            ("preserve_pitch", preserve_pitch),
            ("selected", selected),
            ("snap_offset", snap_offset),
        )
        if value is not None
    }
    return item_ops.add_item(ctx.transport, track, file, at=at, length=length, **kwargs)


@tool(annotations=DESTRUCTIVE, timeout="bulk")
def edit_item(
    ctx: ToolContext,
    track: Annotated[
        str | int | list[str | int] | None,
        Field(description=_TRACK_DESC + "。item を省略するとこのトラックのアイテム全部が対象"),
    ] = None,
    item: Annotated[str | int | list[str | int] | None, Field(description=_ITEM_DESC)] = None,
    position: Annotated[
        str | float | None,
        Field(
            description='移動先の位置（"bar 5" / 秒）。'
            'relative=true なら移動量（"1 bar" で後ろへ、"-1 bar" で前へ）'
        ),
    ] = None,
    length: Annotated[
        str | float | None,
        Field(description='長さ（"8 bars" / 秒）。relative=true なら増減量'),
    ] = None,
    offset: Annotated[
        str | float | None, Field(description="ソースのどこから鳴らすか（頭を切る長さ）")
    ] = None,
    gain: Annotated[
        str | float | None,
        Field(description='音量。"-6dB" のように dB で指定。relative=true なら増減'),
    ] = None,
    fade_in: Annotated[str | float | None, Field(description=_FADE_DESC)] = None,
    fade_out: Annotated[str | float | None, Field(description=_FADE_DESC)] = None,
    fade_in_shape: Annotated[int | str | None, Field(description=_SHAPE_DESC)] = None,
    fade_out_shape: Annotated[int | str | None, Field(description=_SHAPE_DESC)] = None,
    mute: Annotated[bool | None, Field(description="ミュートの on/off")] = None,
    loop: Annotated[
        bool | None,
        Field(description="ソースより長いアイテムで中身を繰り返すか"),
    ] = None,
    name: Annotated[str | None, Field(description="take 名")] = None,
    notes: Annotated[str | None, Field(description=_NOTES_DESC + "。空文字で消す")] = None,
    playrate: Annotated[
        float | None,
        Field(description="再生速度（2.0 で倍速）。**アイテムの長さは追従しない**"),
    ] = None,
    pitch: Annotated[float | None, Field(description="ピッチ（半音、-48〜48）")] = None,
    preserve_pitch: Annotated[
        bool | None, Field(description="速度を変えてもピッチを保つか（既定 on）")
    ] = None,
    selected: Annotated[bool | None, Field(description="選択状態の on/off")] = None,
    snap_offset: Annotated[
        str | float | None, Field(description="スナップ位置（アイテム先頭からの長さ）")
    ] = None,
    to_track: Annotated[
        str | int | None,
        Field(description="別のトラックへ移す（guid は変わらない）"),
    ] = None,
    split: Annotated[
        str | float | None,
        Field(
            description='この位置で 2 つに割る（"bar 5" / 秒）。他の引数とは併用できない。'
            "アイテムの外を指したものは割らずに skipped に入る"
        ),
    ] = None,
    delete: Annotated[
        bool,
        Field(description="true ならアイテムを消す。他の引数とは併用できない"),
    ] = False,
    relative: Annotated[
        bool,
        Field(
            description="true なら position / length / gain を現在値からの増減として扱う。"
            "**複数アイテムをまとめて動かすときはこちら**"
            "（絶対位置だと全部が同じ場所に重なる）"
        ),
    ] = False,
    active_take: Annotated[
        str | int | None,
        Field(
            description='使うテイクに切り替える。テイク名（部分一致可。"_02" で各アイテムの _02 へ）か '
            "list_items の takes にある 0 始まりの index"
        ),
    ] = None,
    takes: Annotated[
        Literal["crop", "explode_in_order", "explode_in_place"] | None,
        Field(
            description="複数テイクの整理。crop=今のテイクだけ残す / explode_in_order=1 つずつ別アイテムにして"
            "後ろへ並べる / explode_in_place=同じ位置に別アイテムとして重ねる。他の引数とは併用できない"
        ),
    ] = None,
    rename_from: Annotated[
        list[str] | None,
        Field(
            description="名前の一覧。対象のアイテムに時間順（同じ位置なら上のトラックから）で付ける。"
            "数が合わなければ何も変えずに止まる"
        ),
    ] = None,
) -> dict[str, Any]:
    """既存アイテムの位置・長さ・フェード・音量を変える。割る・消す・別トラックへ移すのもここ。

    指定しなかった属性は変更しない。複数アイテム × 複数属性を 1 回にまとめてよい
    （1 往復・1 undo なので Ctrl+Z 一回で全部戻る）。

    対象は `item` に guid を渡すのが確実。`track` だけを指定すると
    そのトラックのアイテム全部に同じ変更が入る。

    返り値の `changed` が実際に触った属性、`clamped` はアイテムより長いフェードを
    丸めた記録。`split` したときは左右の両方を返し、右側に `created` と `split_from` が付く。
    `takes` の後は guid が変わることがあるので、返り値の guid を使う。
    """
    kwargs = {
        key: value
        for key, value in (
            ("position", position),
            ("length", length),
            ("offset", offset),
            ("gain", gain),
            ("fade_in", fade_in),
            ("fade_out", fade_out),
            ("fade_in_shape", fade_in_shape),
            ("fade_out_shape", fade_out_shape),
            ("mute", mute),
            ("loop", loop),
            ("name", name),
            ("notes", notes),
            ("playrate", playrate),
            ("pitch", pitch),
            ("preserve_pitch", preserve_pitch),
            ("selected", selected),
            ("snap_offset", snap_offset),
        )
        if value is not None
    }
    return item_ops.edit_item(
        ctx.transport,
        track,
        item,
        to_track=to_track,
        split=split,
        delete=delete,
        relative=relative,
        active_take=active_take,
        takes=takes,
        rename_from=rename_from,
        **kwargs,
    )


@tool(annotations=DESTRUCTIVE, timeout="bulk")
def place_manifest(
    ctx: ToolContext,
    manifest: Annotated[
        str | dict[str, Any],
        Field(
            description="manifest の JSON ファイルのパス（相対パスの素材はこのファイルのフォルダ基準）、"
            "または manifest そのもの（オブジェクト）"
        ),
    ],
    replace: Annotated[
        bool,
        Field(
            description="同じ名前の既存トラックとマーカーを、新しいものを作り終えてから消す（置き直し）。"
            "false で名前がぶつかったら何も作らずに止める"
        ),
    ] = False,
) -> dict[str, Any]:
    """効果音のレイヤー構成（manifest）を、トラック・FX・アイテム・マーカーまで 1 回で置く。

    フォルダ（groups）と子トラック、各トラックの音量・パン・FX、素材アイテム
    （offset / length / gain_db / pitch / playrate / fade_in / fade_out / name）、マーカーを
    **1 往復・1 undo** で作る。add_track / add_fx / add_item を何十回も呼ぶ代わりに使う。

    形: {"video_track": "動画トラック名（任意）",
    "video_source": "動画のファイル名（任意。そのファイルのアイテムの頭を 0 秒とする。1 本のトラックに動画が何本あってもよい。無ければ video_track の最初のアイテム）",
    "reference": {"file": ..., "mute": true}（任意。video_track があれば置かない）,
    "groups": [{"name", "color": [r,g,b], "volume", "tracks": [{"name", "pan", "volume",
    "fx": [{"name", "params"}]}]}],
    "items": [{"track", "file", "position"（秒）, ...}], "markers": [{"t"（秒）, "name"}]}。

    ファイルが無い・FX が挿せないなど途中で失敗したら、作ったものを全部消して止める（部分適用を残さない）。
    返り値の tracks は名前 → guid、origin は動画の 0 秒のタイムライン位置。
    """
    return manifest_ops.place_manifest(ctx.transport, manifest, replace=replace)
