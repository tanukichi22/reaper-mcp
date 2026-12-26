"""L2 ツール: スナップショット。

2 つに分けるのは annotations のため。``snapshot`` はファイルを書く・消すだけで
プロジェクトは変えない（undo では戻らない = IRREVERSIBLE）。``restore_snapshot`` は
プロジェクトを書き換える（1 undo ブロック = DESTRUCTIVE）。
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

from ..ops import snapshot as snapshot_ops
from .registry import DESTRUCTIVE, IRREVERSIBLE, ToolContext, tool

_TRACKS_DESC = "トラック。名前 / guid / index、またはその配列。マスターは \"master\""


@tool(annotations=IRREVERSIBLE, timeout="bulk")
def snapshot(
    ctx: ToolContext,
    action: Annotated[
        Literal["save", "list", "compare", "delete"],
        Field(description="save = 今を残す / list = 一覧 / compare = 差を見る / delete = 消す"),
    ],
    name: Annotated[
        str | None,
        Field(description="save: 名前（同じプロジェクトの中で一意。省略可）"),
    ] = None,
    note: Annotated[str | None, Field(description="save: メモ")] = None,
    measure: Annotated[
        bool | dict[str, Any],
        Field(
            description="save: そのときの音を書き出して測り、数字だけ残す。true = マスター全体、"
            '{"range": ["bar 17", "bar 25"]} で範囲、{"tracks": ["Bass"]} でそのトラックのステムも'
        ),
    ] = False,
    overwrite: Annotated[
        bool, Field(description="save: 同じ名前があれば置き換える")
    ] = False,
    a: Annotated[
        str | None,
        Field(description="compare: 比べる元（id か名前）。delete では消すもの"),
    ] = None,
    b: Annotated[
        str | None,
        Field(description='compare: 比べる先（id か名前）。省略か "current" で今のプロジェクト'),
    ] = None,
    tracks: Annotated[
        str | int | list[str | int] | None,
        Field(description=f"compare: 絞る{_TRACKS_DESC}"),
    ] = None,
) -> dict[str, Any]:
    """プロジェクトの状態をスナップショットとして残し、一覧・比較・削除する。プロジェクトは変えない。

    大きく変える前（ミックスの方針を変える・FX を差し替える）に `action="save"` しておくと、
    あとで `compare` で差を見て、`restore_snapshot` で全部または一部を戻せる。
    残るのはトラックの状態（音量・パン・FX とプラグインの中身・アイテム・エンベロープ・センド）、
    テンポ、マーカー。**音声ファイルそのものは残らない**（パスだけ。元の wav が上書きされていれば新しい中身が鳴る）。

    `compare` は `a` から `b`（省略で今）への差を、音量は dB、FX は表示値で返す。
    `state_only` の FX は表示値が同じでプラグインの中身だけ違うもの（音が同じとは限らないので聴いて確かめる）。
    `unchecked_fx` は読むたびに中身が変わるプラグイン（Kontakt など）で、中身が同じかは比べられない
    （差としては数えない。音色を変えたかどうかはユーザーに聞く）。
    音の前後を比べるには、変更の前と後の両方で `save(measure=true)` してから a と b を compare する
    （今の状態と比べるときは音を測らない）。

    スナップショットは .rpp の隣の `.reaper-mcp/snapshots/` に置くファイルで、undo では戻らない。
    """
    if action == "save":
        return snapshot_ops.snapshot(
            ctx.transport, "save", name=name, note=note, measure=measure,
            overwrite=overwrite, allow_render=ctx.allow_render,
        )
    if action == "list":
        return snapshot_ops.snapshot(ctx.transport, "list")
    if action == "compare":
        return snapshot_ops.snapshot(ctx.transport, "compare", a=a, b=b, tracks=tracks)
    return snapshot_ops.snapshot(ctx.transport, "delete", a=a)


@tool(annotations=DESTRUCTIVE, timeout="bulk")
def restore_snapshot(
    ctx: ToolContext,
    id: Annotated[str, Field(description="戻すスナップショット（id か名前）")],  # noqa: A002
    tracks: Annotated[
        str | int | list[str | int] | None,
        Field(description=f"戻す{_TRACKS_DESC}。省略で全部"),
    ] = None,
    parts: Annotated[
        list[Literal["mix", "fx", "sends", "items", "automation", "tempo", "markers"]] | None,
        Field(
            description="戻す種類。mix = 音量・パン・ミュート・ソロ・位相 / fx = FX チェーン"
            "（FX のオートメーション込み）/ sends = 受けているセンド / items / automation = "
            "トラックのエンベロープ / tempo / markers（この 2 つは tracks を省いたときだけ）。省略で全部"
        ),
    ] = None,
    remove_extra: Annotated[
        bool,
        Field(description="スナップショットの後に足したトラックを消す（既定は残して kept に返す）"),
    ] = False,
    dry_run: Annotated[
        bool, Field(description="戻さずに、戻すと何が変わるかを compare と同じ形で返す")
    ] = False,
    reload_plugins: Annotated[
        bool,
        Field(
            description="中身を比べられないプラグイン（返り値の unverified_fx。Kontakt など）も"
            "送り直して中身を戻す。読み直しに時間がかかる"
        ),
    ] = False,
) -> dict[str, Any]:
    """スナップショットの状態に戻す。全部でも、トラック単位・種類単位でもよい。1 回の Ctrl+Z で取り消せる。

    「ミックスだけ戻す」は `parts=["mix"]`、「Bass の FX だけ」は `tracks=["Bass"], parts=["fx"]`。
    迷ったら `dry_run=true` で先に差を見る。
    戻す直前の状態は自動でスナップショットに残る（返り値の `auto_snapshot`）。
    消えたトラックは作り直す（`recreated`）。スナップショットの後に足したトラックは残す（`kept`）。
    変わっていないトラックには触らない（重いプラグインを読み直さない）。
    読むたびに中身が変わるプラグインは、ほかが同じなら送り直さず `unverified_fx` に返す。
    音色やプリセットも戻したいときは `reload_plugins=true` で呼び直す。
    音声ファイルそのものは戻らない（パスだけ）。
    """
    return snapshot_ops.restore_snapshot(
        ctx.transport,
        id,
        tracks=tracks,
        parts=parts,
        remove_extra=remove_extra,
        dry_run=dry_run,
        reload_plugins=reload_plugins,
        timeout=max(ctx.timeout("bulk"), 120.0),
    )
