"""L2 ツール: プロジェクト全体。"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from ..ops import project as project_ops
from .registry import READ_ONLY, ToolContext, tool, DESTRUCTIVE


@tool(annotations=READ_ONLY, timeout="read", timing=True)
def ping(ctx: ToolContext) -> dict[str, Any]:
    """REAPER への疎通を確認し、バージョンと往復レイテンシを返す。

    接続がおかしいと思ったら最初にこれを呼ぶ。副作用はない。
    """
    return project_ops.ping(ctx.transport)


@tool(annotations=READ_ONLY, timeout="read")
def get_project_state(
    ctx: ToolContext,
    include_fx: Annotated[bool, Field(description="各トラックの FX チェインも含めるか")] = True,
) -> dict[str, Any]:
    """現在のプロジェクト状態（全トラック・テンポ・拍子・カーソル・選択範囲）を取得する。

    トラック名・インデックス・音量・パン・ミュート・ソロ・FX を一度に返す。
    `tempo` / `time_sig` は曲の先頭、途中変化は `tempo_map`。
    他のツールを使う前の状況把握に使う。
    """
    return project_ops.project_state(ctx.transport, include_fx=include_fx)


@tool(annotations=DESTRUCTIVE, timeout="write")
def project(
    ctx: ToolContext,
    action: Annotated[
        str, Field(description='"save" | "save_as" | "open" | "new" | "tabs" | "switch"')
    ],
    path: Annotated[
        str | None,
        Field(description="save_as / open で使う .rpp の絶対パス（相対パスは受け付けない）"),
    ] = None,
    tab: Annotated[
        int | str | None,
        Field(description="switch で前面に出すタブ。tabs が返す id / パス / 名前 / 0 始まりの index"),
    ] = None,
) -> dict[str, Any]:
    """プロジェクトを保存・名前を付けて保存・開く・新規する。タブの一覧と切り替えもする。

    action は "save"（現在の場所へ上書き保存）/ "save_as"（path へ保存）/
    "open"（path を開く）/ "new"（空のプロジェクトを新規）/
    "tabs"（開いているタブの一覧）/ "switch"（tab を前面に出す。元には戻さない）のいずれか。
    **どのツールも前面のタブに当たる。** 別のタブを編集するには先に switch する。
    タブを並べ替えたり閉じたりすると index はずれるので、id で指定するのが確実。
    open / save_as の path は .rpp の**絶対パス**が要る（相対パスは使えない）。
    save_as は既存ファイルを上書きしない（拒否して返す）。
    save は未保存（名前が無い）プロジェクトだと保存ダイアログが出るのを避けるため
    失敗して返す（先に save_as で名前を付けること）。
    open / new は保存していない変更があると呼ぶと失敗して返す。
    --read-only のときはこのツール自体が出ない。
    """
    return project_ops.project(ctx.transport, action, path=path, tab=tab)
