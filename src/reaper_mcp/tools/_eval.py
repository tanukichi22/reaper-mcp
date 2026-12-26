"""L2 ツール: 脱出ハッチ（`--allow-eval` のときだけ出る）。"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from ..ops import eval as eval_ops
from .registry import IRREVERSIBLE, ToolContext, tool


@tool(annotations=IRREVERSIBLE, timeout="bulk", opt_in=True)
def reaper_eval(
    ctx: ToolContext,
    code: Annotated[
        str,
        Field(
            description="REAPER 内で実行する Lua。値を返すなら return を書く"
            '（例: "return reaper.CountSelectedMediaItems(0)"）'
        ),
    ],
    label: Annotated[
        str | None,
        Field(description="undo 履歴に出す短い説明（例: \"選択アイテムを逆再生\"）。省略可"),
    ] = None,
) -> dict[str, Any]:
    """専用ツールで表せない操作のための脱出ハッチ。REAPER 内で Lua を実行し、return した値を返す。

    **まず専用ツールを探すこと。** トラック・MIDI・FX・アイテム・オートメーション・
    書き出しは専用ツールの方が安全で速い。これは、それらで表せない操作にだけ使う。

    - `reaper.*`（ReaScript API）がすべて使える。`io` / `os.execute` / `require` / `load` は無い
    - 返り値は `{"result": <return した値>}`。数値・文字列・真偽値・テーブルだけが返せる。
      トラックなどのハンドルは `"<userdata>"` になるので、名前や `track_guid(tr)` を返す。
      配列は `arr({...})` で包む（包まない空テーブルは `{}` になる）
    - 使えるヘルパ: `resolve_track(spec)`（名前 / guid / 0 始まり index → トラック, index）、
      `track_name(tr)`、`track_guid(tr)`、`vol2db(v)` / `db2vol(db)`、`time_to_mbt(秒)`（→ "5.1.0"）
    - 1 回の呼び出しは 1 つの undo ブロックになり、Ctrl+Z で戻る。読むだけなら履歴は増えない
    - **REAPER のメインスレッドで動く。** 終わらないループを書くと REAPER ごと止まり、
      外から止める手段はない（タイムアウトしても実行は止まらない）
    - エラーの行番号は渡した code の行番号で返る（`eval:3:`）
    """
    return eval_ops.eval_lua(ctx.transport, code, label=label, timeout=ctx.timeout("bulk"))
