"""L2 ツール: FX。"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from ..ops import chain as chain_ops
from ..ops import fx as fx_ops
from ..ops import plugin as plugin_ops
from .registry import DESTRUCTIVE, IRREVERSIBLE, READ_ONLY, WRITE, ToolContext, tool

_PARAMS_DESC = (
    'パラメータ。{"パラメータ名": 値} の形（例 {"freq_high_pass_5": "80Hz"}）。'
    "キーは名前（部分一致可）か、0 始まりの index を数字の文字列で書く"
    '（例 {"9": "100%"}）。同名のパラメータが複数あるときは index を使う。'
    "プラグイン自身のパラメータと REAPER 共通の bypass / wet / delta が同名なら、"
    "名前ではプラグイン側に当たる（REAPER 側は index で指す）。"
    "値は**画面に出ている表示値**で書く: "
    '"80Hz" / "-6dB" / "120 ms" / "4.00" / 数値 / "-inf dB"。'
    "単位は飾りなので照合しない（数だけ見る）。true / false は on/off。"
    "**生の内部値は受け付けない**（プラグインごとに単位が違い、範囲外は黙って化ける）。"
    "指定した順に適用されるので、帯域を有効にしてから周波数を設定する、と書ける。"
)

_FX_DESC = (
    'FX の指定。名前（部分一致可、例 "ReaEQ"）/ get_project_state が返す guid（"{...}"）/ '
    "チェーン内の 0 始まり index。配列でまとめて指定してよい。"
    "同じ FX が 2 つあると名前では選べないので guid を使う"
)


@tool(annotations=DESTRUCTIVE, timeout="bulk")
def add_fx(
    ctx: ToolContext,
    track: Annotated[
        str | int | list[str | int] | None,
        Field(description="挿すトラック。名前（部分一致可）/ guid / index / その配列"),
    ] = None,
    fx: Annotated[
        str | list[str] | None,
        Field(
            description='プラグイン名。"ReaEQ" のような短縮名でも '
            '"VST: ReaEQ (Cockos)" のような完全名でもよい（大文字小文字は問わない）。'
            "**部分一致はしない**（外れたときは候補がエラーで返る）。配列でまとめて挿せる。"
            "chain と同時には指定できない"
        ),
    ] = None,
    chain: Annotated[
        str | None,
        Field(
            description='保存済みの FX チェーンの名前（例 "vocal" / "vocal/lead"）。'
            "中の FX（楽器を含む）を設定ごと丸ごと挿す。**名前は find_fx を引数なしで呼んだときの chains に出る**。"
            "fx / preset / params とは同時に指定できない"
        ),
    ] = None,
    at: Annotated[
        int | None,
        Field(description="チェーン内の挿入位置（0 始まり）。省略すると末尾に足す"),
    ] = None,
    preset: Annotated[
        str | None,
        Field(
            description="挿した直後に適用するプリセット名。"
            "REAPER から見えるプリセットを持たないプラグインもある（その場合はエラーになる）"
        ),
    ] = None,
    params: Annotated[dict[str, Any] | None, Field(description=_PARAMS_DESC)] = None,
    item: Annotated[
        str | int | list[str | int] | None,
        Field(
            description="トラックではなくアイテムの FX（テイク FX）にするとき、そのアイテム。"
            'list_items の guid（track は省略できる）/ "selected" / track と一緒なら index / その配列。'
            "今のテイクが対象になる"
        ),
    ] = None,
) -> dict[str, Any]:
    """FX チェインに FX を挿す（プリセットやパラメータの設定までまとめて 1 往復・1 undo）。

    **重いプラグインは 1 個で 1 秒以上かかり、その間 REAPER の画面が止まる**
    （iZotope Ozone 11 は実測 1.3 秒）。そのため挿入は累計 3 秒で打ち切り、
    挿さなかったぶんを `skipped` に返す。エラーにはならないので、
    残りは呼び直せばよい。

    同じ FX が既にあっても挿す（2 段 EQ は正当な使い方）。その結果チェーンに同名が
    2 つ以上できたら `duplicate_of` が立つ。以後その名前では指せないので guid を使うこと。

    楽器（VSTi）は挿した後にチェーンの先頭へ移す（`moved_to_top`）。
    末尾のままだと前段の FX に信号が来ず、**何も鳴っていないのに誰も気づかない**。

    パラメータ一覧は 64 個以下のときだけ `params` に返す。超えるときは
    `params_omitted` が立つので、`set_fx` に名前の一部を渡して候補を出させること。
    `params` を指定した場合、設定した結果は `applied` に返る。

    `chain` を渡すと、保存済みの FX チェーン（`save_chain` か REAPER で保存したもの）を
    並び順・バイパス状態・プラグインの中身ごと挿す。楽器を含むチェーンは `at` を省略すると
    トラックの先頭に入る。**この PC に入っていないプラグインが中にあるとエラー**になり、
    何も挿さない（その名前がエラーに載る）。

    `item` を渡すと、トラック全体ではなくそのアイテムだけに掛かる（素材 1 つだけに EQ など）。
    挿さっているものは `list_items` の `fx` に出る。
    """
    if chain is not None:
        if fx is not None or preset is not None or params is not None:
            raise ValueError(
                "chain と fx / preset / params は同時に指定できません"
                "（チェーンを挿した後の調整は set_fx で行ってください）"
            )
        return chain_ops.add_chain(ctx.transport, track, chain, at=at, item=item)
    if fx is None:
        raise ValueError('fx（プラグイン名）か chain（保存済みチェーンの名前）を指定してください')
    return fx_ops.add_fx(ctx.transport, track, fx, at=at, preset=preset, params=params, item=item)


@tool(annotations=IRREVERSIBLE, timeout="write")
def save_chain(
    ctx: ToolContext,
    track: Annotated[
        str | int,
        Field(description="保存するトラック（1 本だけ）。名前（部分一致可）/ guid / index"),
    ],
    name: Annotated[
        str,
        Field(
            description='保存する名前（例 "vocal"）。"/" でフォルダに分けられる（例 "vocal/lead"）。'
            "REAPER の FXChains フォルダに <name>.RfxChain として保存される"
        ),
    ],
    fx: Annotated[
        str | int | list[str | int] | None,
        Field(description=_FX_DESC + "。省略するとトラックの FX 全部を保存する"),
    ] = None,
    note: Annotated[
        str | None,
        Field(description="メモ（find_fx の chains に一緒に出る）。空文字で消す。省略すると既存のメモを残す"),
    ] = None,
    overwrite: Annotated[
        bool,
        Field(description="true なら同名のチェーンを上書きする。false（既定）だと同名があればエラー"),
    ] = False,
) -> dict[str, Any]:
    """トラックの FX（楽器を含む）を、名前を付けて FX チェーンとして保存する。

    プラグインの中身（GUI で読み込んだ音色など、パラメータでは表せないもの）も
    バイパス状態も含めて保存される。次からは `add_fx(chain=name)` で挿せる。
    保存先は REAPER の FXChains フォルダなので、REAPER の FX チェーンメニューからも読める。

    **ファイルへの書き込みなので undo では戻らない。** 同名があるときは既定でエラーになり、
    その中身がエラーに載る。上書きするなら `overwrite=true`。
    """
    return chain_ops.save_chain(
        ctx.transport, track, name, fx=fx, note=note, overwrite=overwrite
    )


@tool(annotations=WRITE, timeout="write")
def set_fx(
    ctx: ToolContext,
    fx: Annotated[str | int | list[str | int], Field(description=_FX_DESC)],
    track: Annotated[
        str | int | list[str | int] | None,
        Field(description="対象トラック。名前（部分一致可）/ guid / index / その配列"),
    ] = None,
    params: Annotated[dict[str, Any] | None, Field(description=_PARAMS_DESC)] = None,
    enabled: Annotated[
        bool | None,
        Field(
            description="チェーンのチェックボックス（false でバイパス）。"
            "プラグインが持つ bypass パラメータとは別物"
        ),
    ] = None,
    offline: Annotated[
        bool | None, Field(description="true で FX をオフラインにする（CPU を解放する）")
    ] = None,
    preset: Annotated[str | None, Field(description="適用するプリセット名")] = None,
    at: Annotated[
        int | None, Field(description="チェーン内の移動先 index（0 始まり）")
    ] = None,
    normalized: Annotated[
        bool,
        Field(
            description="true なら params の値を正規化値 0.0〜1.0 として解釈する。"
            "表示値が数値でない・単調でない・空のパラメータはこれでしか設定できない"
        ),
    ] = False,
    delete: Annotated[
        bool, Field(description="true なら FX を消す（他の引数とは併用できない）")
    ] = False,
    item: Annotated[
        str | int | list[str | int] | None,
        Field(
            description="トラックではなくアイテムの FX（テイク FX）にするとき、そのアイテム。"
            'list_items の guid（track は省略できる）/ "selected" / track と一緒なら index / その配列。'
            "今のテイクが対象になる"
        ),
    ] = None,
) -> dict[str, Any]:
    """既存の FX のパラメータ・バイパス・プリセット・並び順を変える（`delete=true` で消す）。

    値は**画面に出ている表示値**で指定する（`{"freq_high_pass_5": "80Hz"}`）。
    内部では表示値を目標に二分探索して設定するので、プラグインごとに単位が違っても
    「80Hz」が「80Hz」になる。返り値の `requested` と `value` を比べれば、
    プラグインが表現できずに丸められたかどうかが分かる。

    表示値が数値として読めない・単調でない・空のパラメータは、当てずっぽうで動かさず
    **エラーで止まる**。両端の表示値がエラーに載るので、`normalized=true` で
    0.0〜1.0 を渡し直すこと。

    パラメータ名が外れたときは、部分一致した候補が index と現在値つきでエラーに載る。
    `params` に `{"freq": ...}` のような短い語を渡すと候補を絞りやすい。
    同名が複数あるときは候補の index を `{"9": ...}` のように数字の文字列キーで渡す。

    ReaEQ の帯域の有効/無効は `<帯域>_enabled`（例 `high_pass_5_enabled`）という
    パラメータとして扱える。**新しい ReaEQ のハイパス帯域は既定で無効**なので、
    周波数だけ変えても音は変わらない。その場合は返り値に `effective: false` が付く
    （勝手には有効化しない）。
    """
    kwargs: dict[str, Any] = {}
    if enabled is not None:
        kwargs["enabled"] = enabled
    if offline is not None:
        kwargs["offline"] = offline
    return fx_ops.set_fx(
        ctx.transport,
        track,
        fx,
        params=params,
        preset=preset,
        at=at,
        normalized=normalized,
        delete=delete,
        item=item,
        **kwargs,
    )


@tool(annotations=READ_ONLY, timeout="read")
def find_fx(
    ctx: ToolContext,
    query: Annotated[
        str | None,
        Field(
            description='名前の部分一致（例 "serum"、"pro-q"）。大文字小文字は問わない。'
            "保存済みの FX チェーン（名前・メモ・中の FX 名）にも当たり、chains に返る"
        ),
    ] = None,
    category: Annotated[
        str | None,
        Field(
            description='カテゴリ（例 "EQ" / "Dynamics" / "Reverb" / "Synth"）。'
            "部分一致するので \"dyn\" で \"Dynamics\" と \"Dynamics - Multiband\" の両方が出る。"
            "**使える綴りは引数なしで呼べば一覧で返る**"
        ),
    ] = None,
    vendor: Annotated[
        str | None,
        Field(
            description='メーカー名（例 "iZotope" / "Waves" / "FabFilter"）。部分一致。'
            '同じ会社が "iZotope" と "iZotope, Inc." のように 2 通りで登録されていることが'
            "あるが、部分一致なので両方まとめて拾える"
        ),
    ] = None,
    folder: Annotated[
        str | None,
        Field(
            description="REAPER の FX ブラウザでユーザーが作ったフォルダの名前。"
            "**本人が選んで入れたものなので、カテゴリ検索より当たりが良い**"
        ),
    ] = None,
    type: Annotated[
        str | None,
        Field(description='種別で絞る（"VST3" / "VST" / "JS" / "CLAP"）。楽器版も一緒に出る'),
    ] = None,
    instruments: Annotated[
        bool | None,
        Field(description="true なら楽器（VSTi など）だけ、false ならエフェクトだけ"),
    ] = None,
    limit: Annotated[int, Field(description="返す最大件数", ge=1, le=400)] = 60,
) -> dict[str, Any]:
    """この PC に入っているプラグインを、カテゴリ・メーカー・フォルダで探す。

    **引数なしで呼ぶと目次が返る**（カテゴリ別・メーカー別・フォルダ別の件数と、
    保存済みの FX チェーンの一覧 `chains`）。
    「コンプを挿したい」と思った時点では検索語が分からないので、まず引数なしで
    呼んで、返ってきた綴りで絞り込むこと。

    返ってくる `name` は `add_fx` にそのまま渡せる完全名。

    カテゴリとメーカーの出どころは REAPER 自身の FX ブラウザと同じデータ
    （リソースフォルダの `reaper-fxtags.ini`）。**全部のプラグインにタグが
    付いているわけではない**（実機では 798 個中 237 個が未分類。その大半は JS）。
    `uncategorized` がその数で、カテゴリ検索だけでは取りこぼすことがある。
    見つからないときは `query` で名前を直接引くか、`vendor` で辿ること。

    絞り込みの結果が `limit` を超えたときは `truncated` が立ち、
    絞り込んだ中でのカテゴリ別・メーカー別の件数が付く（次の 1 手がその中にある）。
    一致 0 件のときも同じく一覧が付くので、綴りを直して呼び直せる。
    """
    return plugin_ops.find_fx(
        ctx.transport,
        query=query,
        category=category,
        vendor=vendor,
        folder=folder,
        type=type,
        instruments=instruments,
        limit=limit,
    )
