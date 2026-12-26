"""L2 のツール登録機構。

数が多く `build_server()` 1 つには収まらないので、ツール定義をモジュールに分け、
文脈（Transport と起動オプション）を `ToolContext` で明示的に渡す。

**ここに出すツールの数が LLM の選択精度を決める。**
既定は ~20 個を目安にする。ただし上限ではない。
増やす前に「畳めないか → Resource に逃がせないか → パックを分けるべきか」を
順に検討し、それでも独立したツールであるべきなら素直に足してよい。

どのツールをどのプロファイルに出すかは `profiles.py` に 1 箇所で書く。
ツール側は、自分がどの仕事で使われるかを知らない。
"""

from __future__ import annotations

import dataclasses
import functools
import importlib.util
import inspect
import typing
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any, TypeVar

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from ..transport.base import BridgeError, Transport

__all__ = [
    "ToolContext",
    "ToolSpec",
    "tool",
    "register_all",
    "registered_tools",
    "selected_tools",
    "missing_extra_tools",
    "guard",
    "strip_timing",
    "TIMING_KEYS",
    "READ_ONLY",
    "READ_ONLY_OPEN_WORLD",
    "WRITE",
    "DESTRUCTIVE",
    "IRREVERSIBLE",
    "DEFAULT_TIMEOUTS",
]

T = TypeVar("T")

# --------------------------------------------------------------------------
# 注釈。クライアントが「確認なしで実行してよいか」を判断する材料になる。
# dry-run は持たず、ここでの分類だけで表現する。
# --------------------------------------------------------------------------

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)

#: 読み取り専用だが外部ネットワーク（GitHub Releases）に触れる。check_for_updates 用。
READ_ONLY_OPEN_WORLD = ToolAnnotations(read_only_hint=True, open_world_hint=True)

#: 属性の変更。undo で戻る。同じ引数で再実行しても結果は同じ。
WRITE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)

#: 消す・増やす。undo では戻るが、再実行すると結果が変わる。
DESTRUCTIVE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=False,
)

#: undo で戻らない（ファイルを書く）。render と、何でもできる reaper_eval。
IRREVERSIBLE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=True,
)

#: 用途別のタイムアウト。
DEFAULT_TIMEOUTS: Mapping[str, float] = {
    "read": 10.0,
    "write": 10.0,
    "bulk": 30.0,  # write_midi / edit_midi / edit_item / reaper_eval
    "render": 600.0,
    # analyze_audio: REAPER がソース 1 本を測る往復。5 分の mp3 で 3 秒前後。
    # 長い曲とセクションの繰り返しに余裕を持たせる
    "analyze": 120.0,
    # check_for_updates: ネット到達（update.py --check の 30 秒）に余裕を持たせる。
    "update": 40.0,
}


#: transport が全レスポンスに足す計測値。
#:
#: 18 ツールすべての返り値に乗ると、LLM が読む JSON に毎回 2 キーのノイズが載る。
#: レイテンシを知りたいのは人間（`ping` / `doctor` / `bench`）だけなので、
#: **L1（ops）では足したまま、L2（MCP ツール）で落とす。**
#: ops を直接呼ぶスクリプトは今までどおり計測値を読める。
TIMING_KEYS = ("_timing_ms", "_reaper_ms")


def strip_timing(value: T) -> T:
    """計測値のキーを落とす。dict でなければ素通し。"""
    if isinstance(value, dict):
        for key in TIMING_KEYS:
            value.pop(key, None)
    return value


@dataclasses.dataclass(frozen=True)
class ToolContext:
    """ツールが実行時に必要とするもの。

    ops には Transport だけを渡す。起動オプションは L2 の登録判断に使い、
    L1 には持ち込まない（ops は純粋な Python ライブラリのままにしておく）。
    """

    transport: Transport
    read_only: bool = False
    allow_render: bool = True
    #: `opt_in` のツール（reaper_eval）を出すか。**プロファイルとは独立。**
    allow_eval: bool = False
    #: プロファイルが選んだツール名。None なら絞らない（full）。
    tools: frozenset[str] | None = None
    timeouts: Mapping[str, float] = dataclasses.field(default_factory=lambda: DEFAULT_TIMEOUTS)
    #: 利用者ごとの設定フォルダ。None なら read_notes が自分で探す。
    personal_dir: Path | None = None

    def timeout(self, kind: str) -> float:
        return self.timeouts.get(kind, DEFAULT_TIMEOUTS["write"])


@dataclasses.dataclass(frozen=True)
class ToolSpec:
    fn: Callable[..., Any]
    name: str
    annotations: ToolAnnotations
    timeout: str
    timing: bool = False
    opt_in: bool = False
    #: ``importlib.util.find_spec`` で見るパッケージ名。無ければツールを出さない。
    requires: str | None = None

    @property
    def writes(self) -> bool:
        return not bool(self.annotations.read_only_hint)

    @property
    def available(self) -> bool:
        if not self.requires:
            return True
        return importlib.util.find_spec(self.requires) is not None


_REGISTRY: list[ToolSpec] = []


def tool(
    *,
    annotations: ToolAnnotations = WRITE,
    timeout: str = "write",
    name: str | None = None,
    timing: bool = False,
    opt_in: bool = False,
    requires: str | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """L2 ツールとして登録する。

    デコレートされる関数は第 1 引数に ``ctx: ToolContext`` を取る。
    MCP に見える署名からは ``ctx`` が落ちる（``register_all`` が束縛する）。

    ``timing=True`` のツールだけが計測値（`TIMING_KEYS`）を返り値に残す。
    レイテンシの報告が仕事のツール（`ping`）以外では付けない。

    ``opt_in=True`` のツールは起動フラグ（``--allow-eval``）が無い限り**登録しない**。
    ``requires`` はその名前のパッケージが ``find_spec`` で見つからないとき出さない。
    torch そのものは import しない（サーバ起動を重くしない）。
    """

    def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        params = list(inspect.signature(fn).parameters)
        if not params or params[0] != "ctx":
            raise TypeError(f"{fn.__name__}: 第 1 引数は ctx: ToolContext でなければなりません")
        if not fn.__doc__:
            raise TypeError(f"{fn.__name__}: docstring が必要です（LLM が読む唯一の説明）")

        _REGISTRY.append(
            ToolSpec(
                fn=fn,
                name=name or fn.__name__,
                annotations=annotations,
                timeout=timeout,
                timing=timing,
                opt_in=opt_in,
                requires=requires,
            )
        )
        return fn

    return decorate


def registered_tools() -> tuple[ToolSpec, ...]:
    """登録済みの全ツール。定義順。"""
    _import_tool_modules()
    return tuple(_REGISTRY)


def selected_tools(ctx: ToolContext) -> Iterator[ToolSpec]:
    """起動オプションを踏まえて、実際に露出するツールだけを返す。

    **弾くのではなく、そもそも登録しない。** LLM に見せなければ選ばれない。
    引数で拒否する方式だと、ツール一覧に出ている以上 LLM は呼びに来る。
    """
    for spec in registered_tools():
        if spec.opt_in:
            if not ctx.allow_eval:
                continue
        elif ctx.tools is not None and spec.name not in ctx.tools:
            continue
        if not spec.available:
            continue
        if ctx.read_only and spec.writes:
            continue
        if not ctx.allow_render and spec.timeout == "render":
            continue
        yield spec


def missing_extra_tools(ctx: ToolContext) -> tuple[ToolSpec, ...]:
    """プロファイルには入るが、追加インストールが無くて出していないツール。"""
    out: list[ToolSpec] = []
    for spec in registered_tools():
        if spec.opt_in:
            continue
        if ctx.tools is not None and spec.name not in ctx.tools:
            continue
        if spec.requires and not spec.available:
            out.append(spec)
    return tuple(out)


def register_all(mcp: Any, ctx: ToolContext) -> tuple[str, ...]:
    """選ばれたツールを MCP サーバに登録する。登録した名前を返す。"""
    names: list[str] = []
    for spec in selected_tools(ctx):
        mcp.add_tool(_bind(spec, ctx), name=spec.name, annotations=spec.annotations)
        names.append(spec.name)
    return tuple(names)


def _bind(spec: ToolSpec, ctx: ToolContext) -> Callable[..., Any]:
    """`ctx` を束縛し、例外を LLM に届く形に変換したラッパを作る。

    MCP の入力スキーマは署名から生成されるので、`ctx` を署名から取り除く。
    `__signature__` を明示すると `inspect.signature` は `__wrapped__` を
    辿らずにこちらを見るので、`functools.wraps` と併用しても壊れない。

    **注釈は文字列のままラッパに移さない。** `from __future__ import annotations` で
    注釈は文字列になっており、pydantic はそれをツールの定義モジュールとは
    別の名前空間で解決しようとする。`Literal[...]` やモジュール定数を注釈に
    書いた瞬間に "is not fully defined" でサーバ全体が起動しなくなるので、
    ここで **定義モジュールの名前空間** を使って先に解決しておく。
    """
    fn = spec.fn
    hints = typing.get_type_hints(fn, include_extras=True)
    signature = inspect.signature(fn)
    without_ctx = [
        param.replace(annotation=hints.get(name, param.annotation))
        for name, param in signature.parameters.items()
        if name != "ctx"
    ]

    keep_timing = spec.timing

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        result = guard(lambda: fn(ctx, *args, **kwargs))
        return result if keep_timing else strip_timing(result)

    wrapper.__signature__ = signature.replace(  # type: ignore[attr-defined]
        parameters=without_ctx,
        return_annotation=hints.get("return", signature.return_annotation),
    )
    wrapper.__annotations__ = {k: v for k, v in hints.items() if k != "ctx"}
    return wrapper


def guard(fn: Callable[[], T], error_cls: type[Exception] = ToolError) -> T:
    """ブリッジのエラーを、LLM が読んで次の手を打てる形にして再送出する。

    **必ず ToolError / ResourceError を投げること。**
    MCP SDK はそれ以外の例外のメッセージをサーバ側に残し、
    クライアントには "Error executing tool <name>" としか返さない。
    「どのトラックが候補か」「どの引数が悪いか」が LLM に届かないと、
    次の手が打てず同じ失敗を繰り返す。
    """
    try:
        return fn()
    except BridgeError as exc:
        raise error_cls(str(exc)) from None
    except (ValueError, TypeError) as exc:
        raise error_cls(f"引数エラー: {exc}") from None


def _import_tool_modules() -> None:
    """ツール定義モジュールを読み込んで `_REGISTRY` を埋める。

    副作用インポートなので 1 箇所に閉じ込める。
    新しいツールのファイルを足したらここに 1 行足す（プロファイルは profiles.py に足す）。
    """
    from . import (  # noqa: F401
        _analyze,
        _automation,
        _eval,
        _fx,
        _item,
        _midi,
        _mix,
        _notes,
        _project,
        _render,
        _snapshot,
        _time,
        _track,
        _transcribe,
        _update,
        _video,
    )
