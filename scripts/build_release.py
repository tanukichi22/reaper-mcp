"""配布物 ``dist/Reaper_MCP_Local.zip`` を決定的に作る（標準ライブラリのみ・git 不要）。

``python scripts/build_release.py [--repo owner/name] [--out DIR]``

ZIP は接頭辞 ``Reaper_MCP/`` を持ち、中に含まれるファイルは固定の順序・固定の
タイムスタンプで書き込む（バイト単位で再現できる）。配布元が ``--repo`` で
与えられたときは ``update-repo.txt`` にその ``owner/name`` を書く。**与えられない
場合は ``update-repo.txt`` を空で同梱する**（リモートを勝手に推測しない）。

同梱するファイル（相対パス・ZIP 内は ``Reaper_MCP/`` の下）:

* ``src/reaper_mcp`` 配下の全 ``*.py`` と全 ``LICENSE``（``transcribe/third_party`` の 2 件を含む）
* ``bridge/reaper_mcp_bridge.lua``
* ``scripts/install.ps1`` / ``scripts/local_bridge.py`` / ``scripts/update.py``
* ``install.bat`` / ``install_full.bat`` / ``uninstall.bat`` / ``update.bat``
* ``README.md`` / ``LICENSE`` / ``pyproject.toml`` / ``uv.lock`` / ``CHANGELOG.md``
* ``docs/`` の利用者向けの資料（``EXTRA_FILES`` を参照）
* ``update-repo.txt``（上記の無指定時は空）
* ``release-files.json``（この zip に含めたファイルの相対パスを ``Reaper_MCP/``
  接頭辞なし・昇順で列挙した JSON。``update-repo.txt`` と ``release-files.json``
  自身は**含めない**）

``scripts/update.py`` の ``MANAGED_FILES``（= 展開時に上書きしてよい白リスト）は
実行時に実在ツリーから作られるため、ここで列挙したファイルと「配布物に何が入るか」を
一致させておくこと。ビルド時に ``scripts/update.py`` 側の白リストも同時に読めるなら
内容の照合はしない（ビルドは「配る物」を作るだけ）。
"""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
import re
from pathlib import Path

# ---------------------------------------------------------------------------
# 同梱するファイルの指定
# ---------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parents[1]

#: ZIP 内の既定の接頭辞。
PREFIX = "Reaper_MCP"

#: 固定日時（1980-01-01 00:00:00 UTC = ZIP で最小の時刻）。決定的ビルドの要。
_FIXED_EPOCH = (1980, 1, 1, 0, 0, 0)

#: 決定的に列挙するトップレベルのファイル。
TOP_FILES = (
    "install.bat",
    "install_full.bat",
    "uninstall.bat",
    "update.bat",
    "README.md",
    "LICENSE",
    "pyproject.toml",
    "uv.lock",
    "CHANGELOG.md",
)

#: 決定的に列挙する単体ファイル（サブディレクトリ配下）。
EXTRA_FILES = (
    "bridge/reaper_mcp_bridge.lua",
    "scripts/install.ps1",
    "scripts/local_bridge.py",
    "scripts/update.py",
    "docs/QUICKSTART-Windows.md",
    "docs/MIX-ANALYSIS.md",
    "docs/UPDATE.md",
    "docs/TOOLS.md",
    "docs/SETTINGS.md",
    "docs/TRANSCRIBE.md",
    "docs/MANUAL-INSTALL.md",
    "docs/TROUBLESHOOTING.md",
)


def _src_py_and_licenses() -> list[str]:
    """``src/reaper_mcp`` 配下の ``*.py`` と ``LICENSE``（ファイル名が LICENSE）を返す。"""
    src = ROOT / "src" / "reaper_mcp"
    out: list[str] = []
    for path in sorted(src.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix == ".py" or path.name == "LICENSE":
            out.append(path.relative_to(ROOT).as_posix())
    return out


def _collect_files() -> list[str]:
    """同梱する相対パス（``/`` 区切り）を、昇順で返す。"""
    names: list[str] = list(TOP_FILES) + list(EXTRA_FILES) + _src_py_and_licenses()
    seen: set[str] = set()
    unique: list[str] = []
    for name in names:
        if name not in seen:
            seen.add(name)
            unique.append(name)
    return sorted(unique)


def _release_files_json(names: list[str]) -> str:
    """``release-files.json`` の内容。``update-repo.txt`` / 自身は含めない。"""
    out = [n for n in names if n not in ("update-repo.txt", "release-files.json")]
    out.sort()
    return json.dumps(out, ensure_ascii=False, indent=2) + "\n"


def _build_zip(repo: tuple[str, str] | None, out_dir: Path) -> Path:
    """ZIP を作り、そのパスを返す。"""
    names: list[str] = _collect_files()
    # 配布元を --repo で受けたときだけ update-repo.txt に書く（無指定は空）。
    repo_txt = f"{repo[0]}/{repo[1]}\n" if repo else ""
    release_json = _release_files_json(names)

    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / f"{PREFIX}_Local.zip"

    # 決定的な書き込み: 固定タイムスタンプ・先頭に Sorted で列挙。
    entries: list[tuple[str, bytes]] = []
    for name in names:
        path = ROOT / name
        if not path.is_file():
            raise FileNotFoundError(name)
        data = path.read_bytes()
        if name == "README.md":
            # 同梱しない資料へのリンクは外す。
            def local_link(match: re.Match[str]) -> str:
                if match[2] in names:
                    return match[0]
                return f"{match[1]}（開発資料・配布 ZIP 対象外）"

            data = re.sub(
                r"\[([^\]\n]+)\]\(((?:docs/)?[\w.-]+\.md)(?:#[^)]*)?\)",
                local_link, data.decode("utf-8"),
            ).encode("utf-8")
        entries.append((f"{PREFIX}/{name}", data))
    entries.append((f"{PREFIX}/update-repo.txt", repo_txt.encode("utf-8")))
    entries.append((f"{PREFIX}/release-files.json", release_json.encode("utf-8")))
    entries.sort(key=lambda e: e[0])

    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
        for arcname, data in entries:
            info = zipfile.ZipInfo(arcname)
            info.date_time = _FIXED_EPOCH
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16  # 通常ファイル
            zf.writestr(info, data)

    return dest


def main(argv: list[str] | None = None) -> int:
    # 英語版 Windows（GitHub Actions など）の既定の文字コードでは日本語を表示できない。
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="reaper-mcp の配布 ZIP を決定的に作る。")
    parser.add_argument(
        "--repo",
        metavar="owner/name",
        help="配布元リポジトリ（update-repo.txt に書く）。省略時は空で同梱（リモートを推測しない）",
    )
    parser.add_argument(
        "--out",
        default=str(ROOT / "dist"),
        help="出力先ディレクトリ（既定: <ROOT>/dist）",
    )
    args = parser.parse_args(argv)

    repo: tuple[str, str] | None = None
    if args.repo:
        parts = args.repo.strip().split("/")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", args.repo) or parts[1] in (".", ".."):
            print("--repo は owner/name の形で指定してください", file=sys.stderr)
            return 2
        repo = (parts[0], parts[1])

    dest = _build_zip(repo, Path(args.out))
    print(f"作成しました: {dest}")
    print(f"  同梱ファイル数: {len(_collect_files()) + 2}（update-repo.txt / release-files.json を含む）")
    print(f"  配布元        : {repo[0]}/{repo[1]}" if repo else "  配布元        : （未指定。update-repo.txt は空）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
