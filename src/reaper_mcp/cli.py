"""CLI: serve / tools / install-bridge / doctor / bench."""

from __future__ import annotations

import argparse
import shutil
import statistics
import sys
import time
from pathlib import Path

from . import BRIDGE_VERSION, __version__
from .core.paths import ENV_MAILBOX, find_mailbox, reaper_resource_dirs, user_config_dir
from .ops import project as project_ops
from .profiles import DEFAULT_PROFILE, profile_names, resolve_profile
from .transport.base import BridgeError

BRIDGE_FILENAME = "reaper_mcp_bridge.lua"


def _use_utf8_console() -> None:
    """コンソール出力を UTF-8 に固定する。

    Windows の既定は cp932 なので、`doctor` が返すトラック名やマーカー名の
    日本語が表示だけ崩れる（REAPER との JSON 往復は UTF-8 で通っている）。
    MCP の stdio は SDK が `sys.stdout.buffer` を自前で UTF-8 で包み直すので、
    ここでテキスト層を変えても serve には影響しない。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):  # 既に detach 済み / パイプでない
            pass


def _find_bridge_source() -> Path:
    """同梱の bridge.lua を探す（ソースツリー / インストール済み wheel の両方）。"""
    here = Path(__file__).resolve()
    candidates = [
        here.parent / "bridge" / BRIDGE_FILENAME,  # wheel: reaper_mcp/bridge/
        here.parents[2] / "bridge" / BRIDGE_FILENAME,  # ソースツリー: <root>/bridge/
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[-1]


BRIDGE_SOURCE = _find_bridge_source()


def _add_exposure_flags(parser: argparse.ArgumentParser) -> None:
    """LLM に何を見せるかのフラグ。serve と tools で同じものを受ける。"""
    parser.add_argument(
        "--read-only",
        action="store_true",
        help="書き込み系ツールを登録しない（LLM の一覧に出さない）",
    )
    parser.add_argument(
        "--no-render",
        action="store_true",
        help="render ツールだけ落とす（ファイルを書く唯一の専用ツール）",
    )
    parser.add_argument(
        "--profile",
        default=DEFAULT_PROFILE,
        help=f"見せるツールの組: {' / '.join(profile_names())}。"
        f"',' で組み合わせられる（例 compose,deliver）。既定 {DEFAULT_PROFILE}",
    )
    parser.add_argument(
        "--allow-eval",
        action="store_true",
        help="reaper_eval（REAPER 内で任意の Lua を実行する脱出ハッチ）を出す。プロファイルとは独立",
    )


def _exposure(args: argparse.Namespace) -> dict[str, object]:
    return {
        "read_only": args.read_only,
        "allow_render": not args.no_render,
        "allow_eval": args.allow_eval,
        "profile": args.profile,
    }


def _cmd_serve(args: argparse.Namespace) -> int:
    from .core.paths import personal_dir
    from .server import build_server, create_transport

    try:
        resolve_profile(args.profile)  # transport を作る前に止める
    except ValueError as exc:
        print(f"起動できません: {exc}", file=sys.stderr)
        return 2

    transport = create_transport(args.mailbox, timeout=args.timeout)
    server = build_server(
        transport, personal_dir=personal_dir(args.mailbox), **_exposure(args)  # type: ignore[arg-type]
    )
    server.run(transport="stdio")
    return 0


def _kind(spec: object) -> str:
    """ツールの種類を表す記号。R=読み取り / W=書き込み / W-=破壊的 / W!=undo で戻らない。"""
    a = spec.annotations  # type: ignore[attr-defined]
    if a.read_only_hint:
        return "R"
    if a.open_world_hint:
        return "W!"
    if a.destructive_hint:
        return "W-"
    return "W"


def _cmd_tools(args: argparse.Namespace) -> int:
    from .server import exposed_tools, make_context
    from .tools.registry import missing_extra_tools

    try:
        options = _exposure(args)
        specs = exposed_tools(**options)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    for spec in specs:
        print(f"  {_kind(spec):<3} {spec.name}")
    print(f"\n{len(specs)} ツール（resource reaper://project/state は常に出ます）")

    hidden = missing_extra_tools(make_context(None, **options))  # type: ignore[arg-type]
    if hidden:
        names = " / ".join(s.name for s in hidden)
        print(
            f"\n{names} は [transcribe] が入っていないので出していません。\n"
            '  uv pip install -e ".[transcribe]" --torch-backend=auto のあと、サーバを再起動してください。\n'
            "  uv sync --extra transcribe や uv run --extra transcribe は使わないでください"
            "（PyPI の CPU 版 torch に置き換わります）"
        )
    return 0


def _cmd_install_bridge(args: argparse.Namespace) -> int:
    if not BRIDGE_SOURCE.is_file():
        print(f"ブリッジスクリプトが見つかりません: {BRIDGE_SOURCE}", file=sys.stderr)
        return 1

    targets = [Path(args.resource_dir)] if args.resource_dir else reaper_resource_dirs()
    if not targets:
        print(
            "REAPER のリソースフォルダを自動検出できませんでした。\n"
            "REAPER の Options > Show REAPER resource path... で確認し、\n"
            "  reaper-mcp install-bridge --resource-dir <そのパス>\n"
            "のように指定してください。",
            file=sys.stderr,
        )
        return 1

    from .core import autostart

    for resource in targets:
        scripts = resource / "Scripts"
        scripts.mkdir(parents=True, exist_ok=True)
        dest = scripts / BRIDGE_FILENAME
        shutil.copyfile(BRIDGE_SOURCE, dest)
        print(f"インストールしました: {dest}")
        startup = scripts / autostart.STARTUP_FILENAME
        if getattr(args, "autostart", False):
            status = autostart.enable(scripts, BRIDGE_FILENAME)
            message = {
                "created": "作りました",
                "added": "書き足しました（既存の中身はそのまま）",
                "already": "既に設定済みです",
            }[status]
            print(f"自動起動: {startup} に{message}")
        elif getattr(args, "no_autostart", False):
            status = autostart.disable(scripts)
            print(
                f"自動起動: {startup} から外しました"
                if status == "removed"
                else "自動起動: 設定されていません（何もしていません）"
            )

    if getattr(args, "autostart", False):
        print(
            "\n次に REAPER を起動したときから、ブリッジが自動で動きます"
            "（今動いている REAPER では、下の手順で一度だけ起動してください）。"
        )
    print(
        "\n次の手順で起動してください:\n"
        "  1. REAPER で Actions > Show action list... を開く\n"
        "  2. [New action] > [Load ReaScript...] で上記の .lua を選ぶ\n"
        f"  3. 一覧から '{BRIDGE_FILENAME}' を選んで [Run]\n"
        "  4. コンソールに '[reaper-mcp] bridge ... started' が出れば成功\n"
        "\nヒント: このアクションはトグルです。ツールバーに登録しておくと便利です。"
        "\n毎回の起動を省くには `reaper-mcp install-bridge --autostart`"
        "（自動で動いている間にアクションを実行すると、止まらずに起動し直します）。"
    )
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    from .transport.filebox import FileboxTransport

    print("=== reaper-mcp doctor ===\n")
    print(f"Python           : {sys.version.split()[0]}  ({sys.platform})")
    print(f"bridge (同梱)    : {BRIDGE_SOURCE}  {'OK' if BRIDGE_SOURCE.is_file() else '見つからない'}")
    print(f"期待する bridge  : {BRIDGE_VERSION}   (パッケージ {__version__})")
    print(f"user config dir  : {user_config_dir()}")
    _print_transcribe_doctor()

    resources = reaper_resource_dirs()
    print(f"REAPER resource  : {', '.join(map(str, resources)) if resources else '未検出'}")
    from .core import autostart

    folder_bridge = auto_enabled = copied = False
    for resource in resources:
        startup = resource / "Scripts" / autostart.STARTUP_FILENAME
        try:
            content = autostart._read(startup)[0]
        except (OSError, UnicodeDecodeError):
            content = ""
        escaped = str(BRIDGE_SOURCE.resolve()).replace("\\", "\\\\").replace('"', '\\"')
        if (f'local __rmcp_bridge = "{escaped}"' in content.splitlines()
                and "if reaper.file_exists(__rmcp_bridge) then dofile(__rmcp_bridge) end" in content.splitlines()):
            print(f"  - {BRIDGE_SOURCE}  [フォルダ内のブリッジ]")
            print("    自動起動: 有効" if BRIDGE_SOURCE.is_file() else "    自動起動: ファイルなし")
            folder_bridge = auto_enabled = True
            continue
        installed = resource / "Scripts" / BRIDGE_FILENAME
        copied = copied or installed.is_file()
        mark = "インストール済" if installed.is_file() else "未インストール"
        print(f"  - {installed}  [{mark}]")
        enabled = autostart.is_enabled(resource / "Scripts")
        auto_enabled = auto_enabled or enabled
        print(f"    自動起動: {'有効' if enabled else '無効'}")

    location = find_mailbox(args.mailbox)
    print(f"\nmailbox          : {location.describe()}")

    transport = FileboxTransport(location.path, timeout=args.timeout)
    age = transport.heartbeat_age()
    if age is None:
        print("heartbeat        : なし → ブリッジ未起動")
    else:
        print(f"heartbeat        : {age:.1f} 秒前 {'(生存)' if transport.is_alive() else '(古い/停止)'}")

    info = transport.bridge_info()
    stale = False
    if info:
        running = info.get("version")
        stale = bool(running) and running != BRIDGE_VERSION
        mark = f"  ← 期待は {BRIDGE_VERSION}" if stale else ""
        print(f"bridge version   : {running}  / REAPER {info.get('reaper')}{mark}")

    if not transport.is_alive():
        if auto_enabled:
            print("\nブリッジが動いていません。REAPER を起動してください（起動済みなら、一度終了して起動し直す）。")
        elif copied:
            print(f"\nブリッジが動いていません。REAPER のアクション一覧で {BRIDGE_FILENAME} を実行してください。")
        else:
            print(
                "\nブリッジがまだ入っていません。"
                "Windows は install.bat、それ以外は `reaper-mcp install-bridge` を実行してください。"
            )
        print(f"mailbox を手動指定する場合は環境変数 {ENV_MAILBOX} を使えます。")
        return 1

    if stale:
        # bridge.lua を書き換えた版でだけここに入る。
        # パッケージの版を上げただけではここに入らない（版を分けている理由）。
        steps = [] if folder_bridge else ["reaper-mcp install-bridge"]
        steps.append(
            "REAPER を起動し直す" if auto_enabled
            else "REAPER でブリッジのアクションを実行し直す（トグルなので 2 回）"
        )
        print("\n警告: REAPER で動いているブリッジの版が、このパッケージの想定と違います。")
        for number, step in enumerate(steps, 1):
            print(f"  {number}. {step}")
        print("  そのままでも動きますが、bridge.lua 側の修正が入っていないことがあります。")

    print("\n--- 疎通テスト ---")
    try:
        result = project_ops.ping(transport)
    except BridgeError as exc:
        print(f"失敗: {exc}", file=sys.stderr)
        return 1

    print(f"REAPER           : {result.get('reaper_version')}")
    print(f"project          : {result.get('project_name') or '(名前なし)'}")
    print(f"tracks           : {result.get('track_count')}   tempo: {result.get('tempo')}")
    print(f"round trip       : {result.get('_timing_ms')} ms  (REAPER 内 {result.get('_reaper_ms')} ms)")
    return 0


def _cmd_bench(args: argparse.Namespace) -> int:
    from .transport.filebox import FileboxTransport

    location = find_mailbox(args.mailbox)
    transport = FileboxTransport(location.path, timeout=args.timeout)
    if not transport.is_alive():
        print("ブリッジが動いていません。先に `reaper-mcp doctor` を実行してください。", file=sys.stderr)
        return 1

    samples: list[float] = []
    for _ in range(args.count):
        started = time.perf_counter()
        project_ops.ping(transport)
        samples.append((time.perf_counter() - started) * 1000)

    samples.sort()
    print(f"n={len(samples)}  往復レイテンシ (ms)")
    print(f"  min    {samples[0]:7.2f}")
    print(f"  median {statistics.median(samples):7.2f}")
    print(f"  p95    {samples[int(len(samples) * 0.95) - 1]:7.2f}")
    print(f"  max    {samples[-1]:7.2f}")
    return 0


def _print_transcribe_doctor() -> None:
    from .transcribe import INSTALL_HINT, available
    from .transcribe.models import MODEL_NOTICES, status as model_status

    print(f"[transcribe]     : {'入っている' if available() else '入っていない'}")
    if not available():
        print(f"  {INSTALL_HINT}")
        return
    try:
        import torch

        cuda = torch.cuda.is_available()
        print(f"  CUDA           : {'使える' if cuda else '使えない（CPU で動く。遅いだけ）'}")
        if cuda:
            print(f"  torch          : {torch.__version__}")
    except Exception as exc:  # noqa: BLE001 — doctor は落とさない
        print(f"  torch          : import に失敗（{exc}）")
    st = model_status()
    print(
        "  モデル         : "
        f"BTC CL {'あり' if st['btc_cl'] else '未取得'} / "
        f"RMVPE {'あり' if st['rmvpe'] else '未取得'}"
        "（無ければ reaper-mcp download-models）"
    )
    print("  学習データ     : 重みは MIT。学習データだけでは除外しない")
    for name, license_, data in MODEL_NOTICES:
        print(f"    - {name}: 重み {license_} / {data}")


def _cmd_download_models(args: argparse.Namespace) -> int:
    from .transcribe import INSTALL_HINT, available
    from .transcribe.models import download_all

    if not available():
        print(INSTALL_HINT, file=sys.stderr)
        return 1
    print("モデルをダウンロードしています…")
    try:
        names = download_all(with_runtime=True)
    except Exception as exc:  # noqa: BLE001
        print(f"失敗: {exc}", file=sys.stderr)
        return 1
    for name in names:
        print(f"  {name}")
    print("完了。最初の analyze_song がダウンロード待ちでタイムアウトしなくなります。")
    return 0


def _cmd_cache(args: argparse.Namespace) -> int:
    from .transcribe.cache import cache_root, clear_jobs

    if args.cache_command != "clear":
        print("使い方: reaper-mcp cache clear", file=sys.stderr)
        return 2
    n = clear_jobs()
    print(f"{n} 件の採譜キャッシュを消しました（{cache_root() / 'jobs'}）")
    return 0


def main(argv: list[str] | None = None) -> int:
    _use_utf8_console()
    parser = argparse.ArgumentParser(prog="reaper-mcp", description="REAPER DAW の MCP サーバ")
    parser.add_argument("--mailbox", help=f"mailbox を明示指定（環境変数 {ENV_MAILBOX} と同等）")
    parser.add_argument("--timeout", type=float, default=10.0, help="1 呼び出しのタイムアウト秒")
    sub = parser.add_subparsers(dest="command")

    serve = sub.add_parser("serve", help="MCP サーバを stdio で起動（既定）")
    _add_exposure_flags(serve)
    serve.set_defaults(func=_cmd_serve)

    tools = sub.add_parser("tools", help="その起動オプションで LLM に見えるツールを一覧する（REAPER 不要）")
    _add_exposure_flags(tools)
    tools.set_defaults(func=_cmd_tools)

    install = sub.add_parser("install-bridge", help="bridge.lua を REAPER の Scripts へコピー")
    install.add_argument("--resource-dir", help="REAPER リソースフォルダを明示指定")
    auto = install.add_mutually_exclusive_group()
    auto.add_argument(
        "--autostart",
        action="store_true",
        help="REAPER の起動時にブリッジを動かす（Scripts/__startup.lua に印付きの 3 行を足す）",
    )
    auto.add_argument(
        "--no-autostart", action="store_true", help="__startup.lua から自動起動の行だけを消す"
    )
    install.set_defaults(func=_cmd_install_bridge)

    sub.add_parser("doctor", help="環境診断と疎通テスト").set_defaults(func=_cmd_doctor)

    bench = sub.add_parser("bench", help="往復レイテンシを実測")
    bench.add_argument("-n", "--count", type=int, default=50)
    bench.set_defaults(func=_cmd_bench)

    dl = sub.add_parser("download-models", help="採譜モデルを先にダウンロードする（[transcribe]）")
    dl.set_defaults(func=_cmd_download_models)

    cache = sub.add_parser("cache", help="採譜キャッシュを操作する")
    cache_sub = cache.add_subparsers(dest="cache_command")
    cache_sub.add_parser("clear", help="分離した音声と採譜結果を消す（モデルは残す）")
    cache.set_defaults(func=_cmd_cache)

    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        # サブコマンド省略時は serve。serve 固有のフラグは既定値で補う。
        args.func = _cmd_serve
        args.read_only = False
        args.no_render = False
        args.profile = DEFAULT_PROFILE
        args.allow_eval = False
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
