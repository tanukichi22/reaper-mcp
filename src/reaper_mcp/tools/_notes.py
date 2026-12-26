"""L2 ツール: 利用者が書いた設定メモ。"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from ..core import notes as notes_core
from ..core.paths import personal_dir
from .registry import READ_ONLY, ToolContext, tool


@tool(annotations=READ_ONLY, timeout="read")
def read_notes(
    ctx: ToolContext,
    name: Annotated[
        str | None,
        Field(description='読むメモの名前（例 "mix"）。省略するとメモの一覧（名前と説明）を返す'),
    ] = None,
) -> dict[str, Any]:
    """ユーザーが自分で書いた設定メモ（マークダウン）を読む。

    メモには、作曲やミックスなどの作業ごとに、使う音源・FX の選び方・保存済みの
    FX チェーンの使い分けなどが書かれている。どのメモをいつ読むかは、
    サーバの説明文の目次と、各メモの `description` に書かれている。

    引数なしで呼ぶと、その時点のメモの一覧と置き場所を返す
    （説明文の目次はサーバ起動時のものなので、後から足したメモはこちらにだけ出る）。
    REAPER は使わない（起動していなくても読める）。
    """
    base = ctx.personal_dir if ctx.personal_dir is not None else personal_dir()
    if name is not None:
        return notes_core.read_note(base, name)

    found = notes_core.list_notes(base)
    folder = str(base / notes_core.NOTES_DIRNAME) if base is not None else None
    out: dict[str, Any] = {
        "folder": folder,
        "notes": [{"name": n.name, "description": n.description} for n in found],
    }
    if not found:
        out["hint"] = (
            "メモはまだありません。folder に <名前>.md を置くと読めるようになります。"
            "先頭に '---' で囲んだ 'description: いつ読むか' を書くと、それが目次に出ます"
        )
    return out
