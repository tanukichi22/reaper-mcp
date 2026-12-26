"""L2 ツール: MIDI。"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

from ..ops import midi as midi_ops
from .registry import DESTRUCTIVE, READ_ONLY, WRITE, ToolContext, tool

_NOTES_DESC = (
    "ノートの配列。1 要素は "
    '{"note":"C3", "start":"5.1.0", "len":"1/4", "vel":96, "chan":1}。'
    "note 以外は省略できる（len は 1/4、vel は 96、chan は 1）。"
    '**C3 = 60 固定**（0〜127 = C-2〜G8）。番号（60）でも書ける。'
    'note に配列を入れると和音（["C3","E3","G3"]）。'
    '{"rest":"1/8"} で休符（書き込みカーソルだけ進む）。'
    "**start を省くと直前のノートの終端に続く**ので、メロディは len だけ書けばよい。"
    '同じ配列に CC なども入れられる: {"cc":1,"value":64} / '
    '{"cc":11,"ramp":[0,127],"start":"bar 5","len":"2 bars","shape":"linear"} / '
    '{"pitchbend":"+2st"}（[0,"+2st"] と len で変化。音源のレンジが ±2 半音でなければ bend_range）/ '
    '{"aftertouch":80} / {"program":5}（0〜127）。'
    "これらは書き込みカーソルを動かさず、start を省くと次のノートと同じ位置に入る。"
    f"1 回に書けるのは合わせて {midi_ops.MAX_NOTES} 個まで。"
)

_ITEM_DESC = (
    'どのアイテムに対してかを guid（"{...}"）か 0 始まりの index で指定する。'
    "省略時の扱いはツールごとに違う（説明を参照）"
)


@tool(annotations=WRITE, timeout="bulk")
def write_midi(
    ctx: ToolContext,
    track: Annotated[
        str | int | list[str | int],
        Field(description="書き込むトラック。名前 / guid / index / その配列"),
    ],
    notes: Annotated[list[dict[str, Any]], Field(description=_NOTES_DESC)],
    at: Annotated[
        str | float | None,
        Field(
            description="アイテムの先頭位置。"
            '"bar 5" / "5.1.0"（小節.拍.tick、1 始まり）/ "2:30" / 秒。'
            "省略すると最初のノートの start（それも無ければ 1 小節目）から始まる"
        ),
    ] = None,
    length: Annotated[
        str | float | None,
        Field(
            description="アイテムの長さ。\"8 bars\" / \"2 beats\" / 秒。"
            "省略するとノート列の終端まで。ノートがはみ出す場合は自動で伸びる"
        ),
    ] = None,
    mode: Annotated[
        Literal["replace", "merge", "append"],
        Field(
            description="replace=中身を置き換える / merge=既存のノートに足す / "
            "append=既存アイテムの末尾から続けて書く"
        ),
    ] = "replace",
    item: Annotated[str | int | None, Field(description=_ITEM_DESC)] = None,
    name: Annotated[
        str | None, Field(description="take 名（後から探す手掛かりになる）")
    ] = None,
) -> dict[str, Any]:
    """ノート列を MIDI アイテムとして書く（複数トラックへの同じ書き込みは 1 回にまとめる）。

    「8 小節のベースライン」なら `track="Bass"`, `at="bar 1"`,
    `notes=[{"note":"E1","len":"1/8"}, ...]` を 1 回で送る。

    `item` を省略した場合、書く範囲に既存の MIDI アイテムが重なっていると
    **作らずにエラーになる**（同じ場所にアイテムが 2 つできると両方鳴るため）。
    エラーには既存アイテムの guid が入るので、置き換えるなら `item` に渡し、
    足すなら `mode="merge"` を付けて呼び直せばよい。

    既存アイテムに書くとき、アイテムは伸びることはあっても縮まない。

    `replace` で消えるのは**書いた種類だけ**（ノートを書けばノート、CC1 を書けば CC1）。
    ノートだけ書き直しても CC は残る（返り値の `cc_count` が残っている数）。
    CC を消すのは `edit_midi` の `cc_edit={"delete":true}`。
    `merge` では、CC を書いた範囲にある同じ CC は新しい方に置き換わる。
    """
    return midi_ops.write_midi(
        ctx.transport, track, notes, at=at, length=length, mode=mode, item=item, name=name
    )


@tool(annotations=READ_ONLY, timeout="read")
def read_midi(
    ctx: ToolContext,
    track: Annotated[
        str | int | list[str | int],
        Field(description="読むトラック。名前 / guid / index / その配列"),
    ],
    item: Annotated[
        str | int | None,
        Field(description=f"{_ITEM_DESC}。省略するとそのトラックの MIDI アイテムを全部読む"),
    ] = None,
    range: Annotated[  # noqa: A002 - LLM から見える名前を優先する
        list[str | float] | None,
        Field(
            description="読む範囲を [開始, 終了] で指定する。どちらも位置"
            '（例 ["bar 5", "bar 9"]）。範囲にかかるノートを返す'
        ),
    ] = None,
) -> dict[str, Any]:
    """MIDI アイテムのノート列を読む。`write_midi` にそのまま渡せる形で返す。

    各ノートは `{"note":"C3", "start":"5.1.0", "len":0.5, "vel":96, "chan":1}`。
    `start` は小節.拍.tick（1 始まり）、`len` は**秒**。
    REAPER 上で選択されているノートには `sel: true`、ミュートには `mute: true` が付く。

    CC・ピッチベンド・アフタータッチ・プログラムチェンジは、あれば `cc` に入る。
    `notes` とつなげて `write_midi` に渡せる（ピッチベンドは -8192〜8191、中央 0）。
    `cc_truncated: true` なら途中で切れているので range で絞って読み直す。

    `outside_item` はアイテムの外にあるノートの数。0 でなければ、
    そのアイテムには**画面に見えていない音**がある（アイテムを縮めてもノートは消えない）。
    """
    return midi_ops.read_midi(ctx.transport, track, item=item, range=range)


@tool(annotations=DESTRUCTIVE, timeout="bulk")
def edit_midi(
    ctx: ToolContext,
    track: Annotated[
        str | int | list[str | int],
        Field(description="対象トラック。名前 / guid / index / その配列"),
    ],
    item: Annotated[
        str | int | None,
        Field(
            description=f"{_ITEM_DESC}。省略時は MIDI アイテムが 1 つならそれ。"
            "2 つ以上あるとエラーになる（候補が guid 付きで返る）"
        ),
    ] = None,
    select: Annotated[
        str | dict[str, Any] | None,
        Field(
            description='どのノートを変えるか。"all"（既定）/ "selected"（REAPER 上の選択）/ '
            '{"pitch_range":["C2","C4"], "time_range":["bar 5","bar 9"], "chan":1}（条件の AND）。'
            '{"cc":11}（または "pitchbend" / "aftertouch" / "program"）で CC を選び、cc_edit で変える'
        ),
    ] = "all",
    quantize: Annotated[
        str | None,
        Field(description='クオンタイズのグリッド（音価）。"1/16" / "1/8" / "1/4t" など'),
    ] = None,
    strength: Annotated[
        float, Field(description="クオンタイズの強さ。1.0 でグリッドぴったり、0.5 で半分寄る")
    ] = 1.0,
    swing: Annotated[
        float,
        Field(description="ハネの量。0.0 でイーブン、1.0 で 3 連のハネ（2:1）"),
    ] = 0.0,
    transpose: Annotated[
        int | None, Field(description="移調する半音数（+12 で 1 オクターブ上）")
    ] = None,
    velocity: Annotated[
        int | list[int] | None,
        Field(
            description="ベロシティ。1〜127（relative=true なら増減値）。"
            "[64, 110] で時間順に 64 → 110 の傾斜（クレッシェンド）"
        ),
    ] = None,
    length_scale: Annotated[
        float | None, Field(description="音の長さの倍率（0.5 で半分、2.0 で倍）")
    ] = None,
    relative: Annotated[
        bool, Field(description="velocity を現在値からの増減として扱う")
    ] = False,
    humanize: Annotated[
        dict[str, Any] | None,
        Field(
            description='発音位置とベロシティを揺らす。{"timing": "10ms", "velocity": 8, "seed": 42}。'
            'timing は ±の範囲（"1/64" のような音価も可）。seed を省くと返り値に seed が返る'
        ),
    ] = None,
    scale: Annotated[
        str | list[str] | None,
        Field(
            description='スケール外の音を近いスケール音に寄せる（等距離なら下）。'
            '"A minor" / "C major pentatonic" / "D dorian" / "E blues" / ["C","D","Eb","G","A"]'
        ),
    ] = None,
    strum: Annotated[
        str | dict[str, Any] | None,
        Field(
            description='和音を 1 音ずつずらす。"30ms"（1 音あたり）か '
            '{"time": "30ms", "direction": "down" | "up" | "alternate"}。終わりの位置は保つ'
        ),
    ] = None,
    cc_edit: Annotated[
        dict[str, Any] | None,
        Field(
            description='select の cc で選んだ CC の値を変える。{"set":64} / {"add":-10} / '
            '{"scale":0.5} / {"delete":true} のどれか 1 つ。ノートの編集とは別の呼び出しにする'
        ),
    ] = None,
) -> dict[str, Any]:
    """既存の MIDI ノートをクオンタイズ・移調・ベロシティ調整する（1 回で全部まとめて）。

    クオンタイズは**開始位置だけ**を動かし、音の長さは保つ（長さを変えるなら `length_scale`）。
    移調して 0〜127 を外れる音があるときは、**1 音も動かさずに**エラーになる。

    どのノートも消さない・足さない。位置と高さと強さを変えるだけ。
    ノートを動かしても CC は動かない。

    1 回で複数を指定したときの順番は固定:
    移調 → スケール → クオンタイズ（スウィング） → ヒューマナイズ → ストラム → 長さの倍率 → ベロシティ。
    返り値の `moved` は、スケール・ヒューマナイズ・ストラムで実際に動いたノートの数。
    """
    return midi_ops.edit_midi(
        ctx.transport,
        track,
        item=item,
        select=select,
        quantize=quantize,
        strength=strength,
        swing=swing,
        transpose=transpose,
        velocity=velocity,
        length_scale=length_scale,
        relative=relative,
        humanize=humanize,
        scale=scale,
        strum=strum,
        cc_edit=cc_edit,
    )
