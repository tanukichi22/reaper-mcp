"""L2 ツール: 映像用の FX（Video Processor）。"""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Image
from mcp.types import CallToolResult, TextContent
from pydantic import Field

from ..ops import frame as frame_ops
from ..ops import video as video_ops
from .registry import DESTRUCTIVE, READ_ONLY, ToolContext, tool


@tool(annotations=DESTRUCTIVE, timeout="bulk")
def video_fx(
    ctx: ToolContext,
    action: Annotated[
        Literal["add", "set", "read", "remove"],
        Field(description="add = 挿す / set = 既にあるものを変える / read = コードとつまみを読む / remove = 消す"),
    ],
    track: Annotated[
        str | int | list[str | int] | None,
        Field(description='トラック。名前（部分一致可）/ guid / index / その配列。"MASTER" で映像全体（マスター）'),
    ] = None,
    item: Annotated[
        str | int | list[str | int] | None,
        Field(
            description="そのアイテムの映像だけに掛けるとき、アイテム。"
            'list_items の guid（track は省略できる）/ "selected" / track と一緒なら index / その配列'
        ),
    ] = None,
    fx: Annotated[
        str | int | None,
        Field(description="どの Video Processor か。guid / index / コード 1 行目の題。1 個しか無ければ省略できる"),
    ] = None,
    code: Annotated[
        str | None,
        Field(description="EEL2 のコード全文（差分ではない）。1 行目を // 題 にする。preset とは同時に指定できない"),
    ] = None,
    preset: Annotated[
        str | None,
        Field(
            description="REAPER 付属などのプリセット名（1 つに決まれば部分一致可）。"
            '名前は REAPER の表示言語。"?" を渡すと何も変えずに一覧がエラーで返る'
        ),
    ] = None,
    params: Annotated[
        dict[str, Any] | None,
        Field(description="つまみの値。{'//@param の表示名': 値}（例 {\"zoom\": -3}）。code / preset の後に入れる"),
    ] = None,
    at: Annotated[int | None, Field(description="add でのチェーン内の位置（0 始まり）。省略で末尾")] = None,
) -> dict[str, Any]:
    """映像を加工する FX（REAPER 内蔵の Video Processor）を扱う。1 undo。

    文字・ズーム・クロマキー・トランジション・色など。よくある加工は preset から始め、
    返ってきた `code` を直して `set` するのが早い。バイパスと並べ替えは set_fx、
    時間で動かすのは write_automation（どちらも返り値の guid で指す）。
    `code` を差し替えても、既定値から動かしてあったつまみは同じ名前へ引き継ぐ（`kept`）。

    コードの書き方（EEL2。文末は `;`、分岐は `条件 ? ( ... ) : ( ... );`、`{ }` は無い）:
    - つまみ: `//@param1:zoom 'zoom' 0 -15 15 0 0.1`（変数 '表示名' 既定 最小 最大 中央 刻み。40 個まで）
    - 変数: project_w / project_h / project_time / time（アイテム内の秒）/ framerate、
      gfx_r,g,b,a（0〜1）、gfx_mode（0 通常 / 1 加算 / 3 乗算、+256 で補間、+0x10000 で元のアルファ）、
      colorspace（色を RGB で扱うなら先頭で `colorspace='RGBA';`）
    - 入力: 0 = 自分の映像、`input_track(0)` = 一覧で自分より上にあるトラックの映像（1 はその次）、-2 = 黒。
      `input_info(入力,w,h)` で大きさ
    - 描画: `gfx_blit(入力,縦横比維持,x,y,w,h)` / `gfx_set(r,g,b,a)` / `gfx_fillrect(x,y,w,h)` /
      `gfx_setfont(高さ,"Arial",'B')` / `gfx_str_measure(#s,w,h)` / `gfx_str_draw(#s,x,y)` /
      `gfx_keyedblit(...)` / `gfx_rotoblit(...)` / `gfx_evalrect(x,y,w,h,"画素ごとのコード")`

    **コンパイルの失敗は REAPER から取れない**（映像が黒くなるか、加工されずに素通りするだけ）。括弧の対応や知らない関数は
    先に調べて `warnings` に出すが、出ないことは動く保証ではない。仕上がりは必ず絵で確かめること
    （映像を画像で見る手段が無ければ、ユーザーに REAPER のビデオウィンドウで見てもらう）。
    """
    return video_ops.video_fx(
        ctx.transport, action, track, item=item, fx=fx, code=code, preset=preset, params=params, at=at
    )


# timeout="render": --no-render のときは出さない（1 コマでも書き出しなので）
@tool(annotations=READ_ONLY, timeout="render")
def video_frame(
    ctx: ToolContext,
    at: Annotated[
        str | float | list[str | float] | None,
        Field(
            description='見る位置。"bar 5" / "5.1.0" / "2:30" / 秒。配列で 8 か所まで'
            "（動きやトランジションは前・途中・後を並べる）。省略すると編集カーソルの位置"
        ),
    ] = None,
    size: Annotated[
        list[int] | None,
        Field(
            description="画像の [幅, 高さ]。省略するとプロジェクトの映像サイズの縦横比で長辺 960 まで、"
            "サイズが未設定なら 960x540。縦長の動画なら [540, 960] のように渡す"
        ),
    ] = None,
) -> CallToolResult:
    """映像を 1 コマ書き出して画像で返す。**プロジェクトは変えない。**

    トラックと FX を全部通した、書き出しと同じ絵。縦横比は保ち、余った所は黒になる。
    1 コマごとに REAPER の画面が 1 秒ほど止まる。画像は 256 色の GIF なので、
    グラデーションの縞や細かい色の差は実際の映像には無いことがある。
    真っ黒なら、その位置に映像が無いか、video_fx のコードがコンパイルに失敗している
    （失敗しても黒くならず、加工だけが抜けることもある）。
    """
    info, images = frame_ops.video_frame(ctx.transport, at, size=size, timeout=ctx.timeout("render"))
    return CallToolResult(
        content=[
            TextContent(type="text", text=json.dumps(info, ensure_ascii=False)),
            *(Image(data=data, format="gif").to_image_content() for data in images),
        ]
    )
