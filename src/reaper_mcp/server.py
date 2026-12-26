"""L2: MCP サーバ。

ツールの定義は `tools/` にある。ここは組み立てるだけ。
どのツールを露出するかは `ToolContext`（--read-only / --profile / --allow-eval 等）が決める。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError

from .core import notes as notes_core
from .core.paths import find_mailbox
from .ops import project as project_ops
from .profiles import resolve_profile
from .tools.registry import (
    DEFAULT_TIMEOUTS,
    ToolContext,
    ToolSpec,
    guard,
    register_all,
    registered_tools,
    selected_tools,
    strip_timing,
)
from .transport.base import Transport
from .transport.filebox import FileboxTransport

__all__ = ["build_server", "create_transport", "make_context", "exposed_tools", "build_instructions"]

#: 書き込みツールが 1 つでも出ているときだけ載せる段落の目印。
_WRITES = "*writes"

# **説明文は、出ているツールの分だけ載せる**。
# deliver に find_fx は無いのに「find_fx を呼んでください」と書いてあると、
# LLM は一覧に無いツールを呼びに行って失敗する。プロファイルを入れて初めて起きる壊れ方。
#
# 段落の条件は 3 種類。None = いつも / frozenset = どれか 1 つが出ていれば /
# tuple = 全部が出ていれば（2 つのツールをまたぐ手順。mix には analyze_audio があって render が無い）。
_SECTIONS: tuple[tuple[frozenset[str] | tuple[str, ...] | str | None, str], ...] = (
    (
        None,
        """\
REAPER DAW を操作するサーバです。

- プロジェクトの現状は resource `reaper://project/state` で読めます。
  トラック一覧を知りたいだけならツールを呼ばずにこれを読んでください。
- トラックは名前（部分一致可、例 "bass"）でも 0 始まりのインデックスでも指定できます。
  名前が複数のトラックに一致した場合は候補を挙げてエラーになるので、より具体的な名前で再試行してください。
  **候補の名前が同じ**ときは名前では選べません。返り値の `guid`（`"{...}"`）を渡してください。
  guid は並べ替えでも改名でも変わらず、古くなった場合は別のトラックに当たらず必ず失敗します。
  index も使えますが、トラックを足したり並べ替えたりするとずれます。
  同名のトラックは作れません。既にある名前で add_track するとエラーになり、
  既存トラックの index と guid が返るので、それをそのまま使ってください。
- 音量は "-6dB" のような dB 表記、パンは -1.0〜1.0 か "L50" / "center" で指定します。
- 位置は "bar 5"（5 小節目の頭）/ "5.1.0"（小節.拍.tick）/ "2:30" / 12.5（秒）で指定します。
  **小節も拍も画面表示と同じ 1 始まり**です（曲の先頭は "bar 1" = "1.1.0"）。
- 長さは "8 bars" / "2 beats" / "1/4"（音価。"1/8." で付点、"1/4t" で 3 連）/ 秒 で指定します。
  位置と長さは別物なので混ぜないでください（"bar 5" は位置、"5 bars" は長さ）。
""",
    ),
    (
        frozenset({"set_tempo"}),
        """\
- テンポと拍子は set_tempo で変えます。bpm と time_sig は 1 回でまとめてよい。
  at を省くと曲の先頭、指定するとその位置にマーカーを置きます（既にあれば上書き）。
  途中変化は get_project_state の tempo_map で読めます。先頭のマーカーは消せません。
""",
    ),
    (
        frozenset({"write_midi", "read_midi", "edit_midi"}),
        """\
- MIDI のノートは {"note": "C3", "start": "5.1.0", "len": "1/4", "vel": 96, "chan": 1} で書きます。
  **C3 = 60 固定**です（REAPER の表示設定には追従しません）。note 以外は省略でき、
  **start を省くと直前のノートの終端に続きます**。note に配列を入れると和音、
  {"rest": "1/8"} で休符。read_midi は同じ形で返すので、読んだものをそのまま書き戻せます。
  同じ場所に MIDI アイテムが 2 つあると両方鳴るので、重なる write_midi は
  既存アイテムの guid を添えて拒否されます。mode="merge" で足すか item=guid で置き換えてください。
  CC・ピッチベンドなども同じ配列に {"cc": 1, "value": 64} の形で書けます（read_midi では `cc` に返ります）。
""",
    ),
    (
        frozenset({"list_items", "add_item", "edit_item"}),
        """\
- 音声ファイルは add_item で置きます。パスは絶対パスかプロジェクトからの相対パス。
  置く位置を省略すると編集カーソルの位置に置かれ、長さを省略するとソースの長さになります。
  フェード・音量・名前は置くのと同じ呼び出しで指定できます（1 往復・1 undo）。
  既存アイテムは list_items で探し、返ってきた `guid` を edit_item に渡して編集します
  （guid は並べ替えや編集をまたいでも変わりません。index はずれます）。
  list_items が返さない属性は「既定のまま」という意味です（mute / loop / offset など）。
  edit_item は割る（split）・消す（delete）・別トラックへ移す（to_track）も兼ねます。
  複数のアイテムをまとめて動かすときは relative=true を使ってください
  （絶対位置だと全部が同じ場所に重なります）。
""",
    ),
    (
        frozenset({"find_fx"}),
        """\
- **どのプラグインが入っているか分からないときは find_fx を引数なしで呼んでください。**
  カテゴリ（EQ / Dynamics / Reverb …）・メーカー・ユーザーが作ったフォルダの件数一覧が返るので、
  そこから `category="Dynamics"` `vendor="iZotope"` のように絞ります。
  返ってくる名前は add_fx にそのまま渡せます。**当てずっぽうで add_fx を呼ぶ前にこちらを使ってください。**
  目次の `chains` は保存済みの FX チェーン（楽器を含む）で、add_fx(chain="名前") で丸ごと挿せます。
""",
    ),
    (
        frozenset({"save_chain"}),
        """- save_chain はトラックの FX を名前付きの FX チェーンとして保存します（プラグインの中身ごと）。
  REAPER の FXChains フォルダに書くファイルなので undo では戻らず、REAPER のメニューからも読めます。
""",
    ),
    (
        frozenset({"snapshot"}),
        """- 大きく変える前（ミックスの方針を変える・FX を差し替える）に snapshot(action="save") しておくと、
  あとで compare で差を見て、restore_snapshot で戻せます。
  戻すときは parts / tracks で必要な分だけ戻してください。迷ったら dry_run=true で先に見ます。
  音声ファイルそのものは残りません。音の前後を比べるには、前と後の両方で save(measure=true) してから compare します。
""",
    ),
    (
        frozenset({"add_fx", "set_fx"}),
        """\
- FX のパラメータは**画面に出ている表示値**で指定します（"80Hz" / "-6dB" / "4.00" / true）。
  単位は照合しないので数だけ合っていれば構いません。内部値は受け付けません。
  表示値が数値でない・単調でない・空のパラメータは当てずっぽうで動かさずエラーになります。
  そのときは両端の表示値が返るので normalized=true で 0.0〜1.0 を渡してください。
  パラメータ名が複数に一致したときは、エラーに出る index を `{"9": 値}` のように
  数字の文字列キーで渡してください。プラグイン自身のパラメータと REAPER 共通の
  wet / bypass / delta が同名なら、名前ではプラグイン側に当たります。
  **挿したての ReaEQ はハイパス帯域が無効**で、周波数だけ変えても音は変わりません。
  帯域は `high_pass_5_enabled` のような疑似パラメータで有効にできます（返り値の
  `effective: false` はその設定が音に影響していないという意味です）。
""",
    ),
    (
        frozenset({"video_fx"}),
        """\
- 映像の加工（文字・ズーム・クロマキー・トランジション・色など）は video_fx で行います。
  REAPER 内蔵の Video Processor を挿し、EEL2 のコードかプリセットで中身を決めます。
""",
    ),
    (
        frozenset({"video_frame"}),
        """\
- 映像は video_frame で画像として見られます。映像を変えたら、これで絵を確かめてから報告してください。
""",
    ),
    (
        frozenset({"tune"}),
        """\
- 「-16 LUFS に」「低域を 3dB 抑えて」のように数字で合わせたいときは、set_fx や set_track で値を変えて
  測るのを繰り返さず、tune を 1 回呼んでください。どのパラメータをどの範囲で動かすかは、あなたが決めます。
""",
    ),
    (
        frozenset({"analyze_audio"}),
        """\
- analyze_audio は音声を数字にします。音そのものは聴けないので、判断は返ってきた数字でしてください
  （質感・奥行きのように数字で言えないことは、言えないと伝えてください）。
  参考曲と比べるときは compare に渡し、返ってくる diff を使ってください（自分で引き算しない）。
  テンポは倍と半分を区別できないので候補が 2 つ返ります。自分のプロジェクトのテンポは
  get_project_state が正しい値を返します。
""",
    ),
    (
        frozenset({"analyze_song"}),
        """\
- analyze_song は参考曲のファイルから、小節ごとのコード・セクション構成・メロディとベースの音符の要約を返します。
  初回は待たずに {id, status: "running"} を返します。同じ file でもう一度呼ぶと状態確認です。
  GPU なら数十秒、CPU だけなら数分かかることがあります。
  中身は get_part(id, part, bars=) で範囲を指定して取ります（part は melody / bass / chords）。
  音符は write_midi と同じ形です。位置は参考曲の小節.拍.tick なので、テンポの違うプロジェクトにも移せます。
""",
    ),
    (
        ("analyze_audio", "render"),
        """\
- 今のミックスを測るときは、先に render で書き出し、返ってきた `file` を analyze_audio の source に渡してください。
""",
    ),
    (
        _WRITES,
        """\
- 書き込み操作は 1 回の呼び出しが 1 つの undo ブロックになります。
  複数の属性を変えたいときは 1 回の呼び出しにまとめてください（ユーザーが Ctrl+Z で一度に戻せます）。
- 対象は配列でも指定できます。複数トラックへの同じ変更は 1 回の呼び出しにまとめてください。
""",
    ),
    (
        frozenset({"reaper_eval"}),
        """\
- **reaper_eval は専用ツールで表せない操作のための脱出ハッチです。**
  まず一覧にある専用ツールで表せないかを考え、表せないときだけ使ってください。
  書いた Lua は REAPER のメインスレッドで動くので、終わらないループを書くと REAPER ごと止まります。
""",
    ),
)


def build_instructions(specs: Sequence[ToolSpec], notes_index: str | None = None) -> str:
    """露出するツールに合わせてサーバの説明文を組み立てる。

    ``notes_index`` はユーザーの設定メモの目次。
    read_notes が出ているときだけ末尾に足す。本文は載せない。
    """
    names = {spec.name for spec in specs}
    writes = any(spec.writes for spec in specs)
    parts = []
    for trigger, text in _SECTIONS:
        if trigger is None or (trigger == _WRITES and writes):
            parts.append(text)
        elif isinstance(trigger, frozenset) and trigger & names:
            parts.append(text)
        elif isinstance(trigger, tuple) and set(trigger) <= names:
            parts.append(text)
    if notes_index and "read_notes" in names:
        parts.append(notes_index)
    return "".join(parts)


def create_transport(mailbox: str | None = None, timeout: float = 10.0) -> FileboxTransport:
    location = find_mailbox(mailbox)
    return FileboxTransport(location.path, timeout=timeout)


def make_context(
    transport: Transport | None,
    *,
    read_only: bool = False,
    allow_render: bool = True,
    allow_eval: bool = False,
    profile: str | None = None,
    personal_dir: Path | None = None,
) -> ToolContext:
    """起動オプションを検証して `ToolContext` にする。プロファイル名の誤りはここで止まる。"""
    tools = resolve_profile(profile)
    if tools is not None:
        missing = sorted(tools - {spec.name for spec in registered_tools()})
        if missing:
            # profiles.py の書き間違い。黙って無視するとそのツールがどこにも出なくなる
            raise ValueError(f"profiles.py が存在しないツールを指しています: {', '.join(missing)}")
    return ToolContext(
        transport=transport,  # type: ignore[arg-type]  # 一覧を出すだけなら要らない
        read_only=read_only,
        allow_render=allow_render,
        allow_eval=allow_eval,
        tools=tools,
        timeouts=DEFAULT_TIMEOUTS,
        personal_dir=personal_dir,
    )


def exposed_tools(**options: object) -> tuple[ToolSpec, ...]:
    """その起動オプションで LLM に見えるツール（`reaper-mcp tools` 用。REAPER は要らない）。"""
    return tuple(selected_tools(make_context(None, **options)))  # type: ignore[arg-type]


def build_server(
    transport: Transport,
    *,
    name: str = "reaper",
    read_only: bool = False,
    allow_render: bool = True,
    allow_eval: bool = False,
    profile: str | None = None,
    personal_dir: Path | None = None,
) -> MCPServer:
    """``personal_dir`` を渡したときだけ、設定メモの目次を説明文に載せる。

    省略時に既定の場所を探さないのは、テストや組み込み利用で
    **その PC の利用者のメモが説明文に混ざらない**ようにするため（CLI の serve が渡す）。
    """
    from . import __version__

    ctx = make_context(
        transport,
        read_only=read_only,
        allow_render=allow_render,
        allow_eval=allow_eval,
        profile=profile,
        personal_dir=personal_dir,
    )
    notes_index = notes_core.index_text(notes_core.list_notes(personal_dir))
    instructions = build_instructions(tuple(selected_tools(ctx)), notes_index)
    mcp = MCPServer(name, version=__version__, instructions=instructions)
    register_all(mcp, ctx)

    @mcp.resource(
        "reaper://project/state",
        name="REAPER project state",
        mime_type="application/json",
    )
    def project_state_resource() -> str:
        """現在の REAPER プロジェクト状態（ツール枠を消費せずに読める）。"""
        state = guard(
            lambda: project_ops.project_state(transport, include_fx=True), ResourceError
        )
        return json.dumps(strip_timing(state), ensure_ascii=False, indent=2)

    return mcp
