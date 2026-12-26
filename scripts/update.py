"""GitHub Releases の安定版を確認し、配布ファイルだけを更新する。Python 3.12+。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path, PureWindowsPath

ASSET_NAME = "Reaper_MCP_Local.zip"
REPO_FILE = "update-repo.txt"
MANIFEST = "release-files.json"
LIMIT = 64 * 1024 * 1024
FIXED = {
    "pyproject.toml", "README.md", "LICENSE", "uv.lock", "CHANGELOG.md",
    "install.bat", "install_full.bat", "uninstall.bat", "update.bat",
    "scripts/install.ps1", "scripts/local_bridge.py", "scripts/update.py",
    "bridge/reaper_mcp_bridge.lua",
}
REQUIRED = FIXED | {"src/reaper_mcp/__init__.py", "src/reaper_mcp/__main__.py"}


class UpdateError(Exception):
    pass


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _read_repo_file() -> str:
    path = _repo_root() / REPO_FILE
    repo = path.read_text("utf-8-sig").strip() if path.is_file() else ""
    if not repo:
        raise UpdateError("更新元が未設定です。update-repo.txt に信頼する GitHub の owner/repository を1行で指定してください。")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", repo) or repo.split("/")[1] in (".", ".."):
        raise UpdateError("更新元は owner/repository の形式で指定してください。")
    return repo


def _project(root: Path) -> dict:
    return tomllib.loads((root / "pyproject.toml").read_text("utf-8"))["project"]


def _parse_version(version: str) -> tuple[int, ...]:
    if not re.fullmatch(r"v?[0-9]+\.[0-9]+\.[0-9]+", version):
        raise UpdateError(f"安定版のバージョンではありません: {version!r}")
    return tuple(map(int, version.removeprefix("v").split(".")))


def _http_get(url: str) -> dict:
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json", "User-Agent": "reaper-mcp-updater",
    })
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read(2_000_000))


def check() -> dict:
    info = dict(current_version=None, latest_version=None, update_available=False, error=None)
    try:
        current = info["current_version"] = _project(_repo_root())["version"]
        repo = info["repository"] = _read_repo_file()
        release = _http_get(f"https://api.github.com/repos/{repo}/releases/latest")
        tag = release["tag_name"]
        if release.get("draft") or release.get("prerelease"):
            raise UpdateError("下書き・プレリリースは対象外です。")
        available = _parse_version(tag) > _parse_version(current)
        latest = tag.removeprefix("v")
        notes = "".join(c for c in (release.get("body") or "") if c.isprintable() or c == "\n")
        info.update(latest_version=latest, latest_tag=tag, release_name=release.get("name"),
                    release_notes=notes[:8000] + ("…" if len(notes) > 8000 else ""))
        if available:
            url = f"https://github.com/{repo}/releases/download/{tag}/{ASSET_NAME}"
            asset = next((a for a in release["assets"] if a["name"] == ASSET_NAME), None)
            if not asset or asset.get("browser_download_url", "").casefold() != url.casefold():
                raise UpdateError("指定リポジトリの配布 ZIP が見つかりません。")
            digest = asset.get("digest") or ""
            if not re.fullmatch("sha256:[0-9a-f]{64}", digest):
                raise UpdateError("GitHub が提供する SHA256 を確認できません。")
            info["asset"] = dict(url=asset["browser_download_url"], sha256=digest[7:])
        info.update(update_available=available, up_to_date=not available)
    except Exception as exc:
        info["error"] = str(exc)
    return info


def _download(url: str, expected_sha256: str, path: Path) -> None:
    h = hashlib.sha256()
    with urllib.request.urlopen(url, timeout=60) as resp, path.open("xb") as out:
        while chunk := resp.read(1024 * 1024):
            if out.tell() + len(chunk) > LIMIT:
                raise UpdateError("配布 ZIP の容量が上限を超えています。")
            h.update(chunk)
            out.write(chunk)
    if h.hexdigest() != expected_sha256:
        raise UpdateError("配布 ZIP の SHA256 が一致しません。")


def _allowed(rel: str) -> bool:
    if not re.fullmatch(r"[A-Za-z0-9_./-]+", rel):
        return False
    if any(not p or p.startswith(".") or p.endswith(".") or PureWindowsPath(p).is_reserved()
           for p in rel.split("/")):
        return False
    return (rel in FIXED or (rel.startswith("docs/") and rel.endswith(".md"))
            or (rel.startswith("src/reaper_mcp/") and rel.endswith((".py", "/LICENSE"))))


def _manifest(root: Path) -> set[str]:
    items = json.loads((root / MANIFEST).read_text("utf-8"))
    if not isinstance(items, list) or not all(isinstance(p, str) and _allowed(p) for p in items):
        raise UpdateError("配布ファイル一覧に対象外のパスがあります。")
    if len(set(p.lower() for p in items)) != len(items) or not REQUIRED.issubset(items):
        raise UpdateError("配布ファイル一覧に重複または不足があります。")
    return set(items) | {MANIFEST}


def _stage(archive: Path, stage: Path, info: dict) -> set[str]:
    seen = set()
    with zipfile.ZipFile(archive) as zf:
        if len(zf.infolist()) > 4096 or sum(x.file_size for x in zf.infolist()) > LIMIT:
            raise UpdateError("展開サイズが上限を超えています。")
        for entry in zf.infolist():
            prefix = "Reaper_MCP/"
            rel = entry.filename.removeprefix(prefix)
            if (not entry.filename.startswith(prefix) or stat.S_ISLNK(entry.external_attr >> 16)
                    or rel in seen or not (rel in (REPO_FILE, MANIFEST) or _allowed(rel))):
                raise UpdateError(f"配布 ZIP のパスが不正です: {entry.filename!r}")
            dest = stage / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("xb") as f:
                f.write(zf.read(entry))
            seen.add(rel)
    files = _manifest(stage)
    if files | {REPO_FILE} != seen or (stage / REPO_FILE).read_text("utf-8").strip().lower() != info["repository"].lower():
        raise UpdateError("配布元またはファイル一覧が一致しません。")
    if _project(stage)["version"] != info["latest_version"] or _project(stage)["name"] != "reaper-mcp":
        raise UpdateError("ZIP のバージョンまたはプロジェクト名が一致しません。")
    return files


def _find_uv() -> Path | None:
    """ローカル / 既存の uv を探す。無ければ None。"""
    root = _repo_root()
    candidates = [
        root / ".runtime" / "uv.exe",
        root / ".runtime" / "bin" / "uv.exe",
        Path(os.path.expanduser("~")) / ".local" / "bin" / "uv.exe",
    ]
    for c in candidates:
        if c.is_file():
            return c
    # PATH 上の uv
    found = shutil.which("uv.exe") or shutil.which("uv")
    return Path(found) if found else None


def _venv_python() -> Path:
    return _repo_root() / ".venv" / "Scripts" / "python.exe"


def _run(cmd: list, env: dict) -> None:
    proc = subprocess.run(cmd, cwd=_repo_root(), env=env, capture_output=True,
                          text=True, encoding="utf-8", errors="replace")
    if proc.returncode:
        raise UpdateError((proc.stderr or proc.stdout or "コマンド失敗")[-2000:])


def _environment() -> dict:
    cache = _repo_root() / "cache"
    tmp = cache / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    return dict(os.environ, UV_CACHE_DIR=str(cache / "uv"), TEMP=str(tmp), TMP=str(tmp),
                PYTHONUTF8="1", UV_PYTHON_DOWNLOADS="never")


def _reinstall_deps() -> None:
    uv = _find_uv()
    if not uv:
        raise UpdateError("uv が見つからないため依存関係を更新できません。")
    root = _repo_root()
    transcribe = (root / ".venv/Lib/site-packages/beat_this").is_dir()
    extra = "transcribe" if transcribe else "analysis"
    cmd = [uv, "pip", "install", "--python", _venv_python(), "-e", f".[{extra}]"]
    if transcribe:
        cmd.append("--torch-backend=auto")
    _run(cmd, _environment())


def _smoke_test() -> None:
    env = _environment()
    _run([_venv_python(), "-I", "-c",
          "import numpy, soundfile, reaper_mcp.analysis.mix, reaper_mcp; "
          f"assert reaper_mcp.__version__ == {_project(_repo_root())['version']!r}"], env)
    _run([_venv_python(), "-I", "-m", "reaper_mcp", "tools"], env)


def _replace(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as f:
        tmp = Path(f.name)
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def _restore_env(snapshot: Path, venv: Path) -> None:
    # Python 自身は実行中でロックされるため、変化したファイルだけを戻す。
    import filecmp
    for path in venv.rglob("*"):
        if path.is_file() and not (snapshot / path.relative_to(venv)).exists():
            path.unlink()
    for path in snapshot.rglob("*"):
        if path.is_file():
            dest = venv / path.relative_to(snapshot)
            if not dest.is_file() or not filecmp.cmp(path, dest, shallow=False):
                _replace(path, dest)


def _install(stage: Path, files: set[str], backup: Path) -> None:
    root = _repo_root()
    if not (root / ".reaper-mcp-local").is_file() or (root / ".git").exists():
        raise UpdateError("インストール済みの配布版で実行してください。開発用フォルダは更新しません。")
    old = _manifest(root)
    for rel in old | files:
        path = root / rel
        if path.resolve() != path or path.is_symlink() or (path.exists() and not path.is_file()):
            raise UpdateError(f"リンクまたは対象外のパスです: {rel}")
        if rel not in old and path.exists():
            raise UpdateError(f"配布対象外の既存ファイルと重複しています: {rel}")
    before, after = _project(root), _project(stage)
    deps = any(before.get(key) != after.get(key) for key in
               ("dependencies", "optional-dependencies", "requires-python"))
    backup.mkdir(parents=True)
    for rel in old:
        if (root / rel).is_file():
            dest = backup / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root / rel, dest)
    snapshot = stage.parent / "previous-env"
    venv = root / ".venv"
    if deps:
        shutil.copytree(venv, snapshot)
    changed = []
    installing_deps = False
    try:
        for rel in sorted(old | files):
            path = root / rel
            if rel in files:
                _replace(stage / rel, path)
            else:
                path.unlink(missing_ok=True)
            changed.append(rel)
        if deps:
            installing_deps = True
            _reinstall_deps()
        _smoke_test()
    except BaseException as exc:
        errors = []
        for rel in reversed(changed):
            try:
                if (backup / rel).exists():
                    _replace(backup / rel, root / rel)
                else:
                    (root / rel).unlink(missing_ok=True)
            except OSError as error:
                errors.append(str(error))
        if installing_deps:
            try:
                _restore_env(snapshot, venv)
            except OSError as error:
                errors.append(str(error))
                snapshot.rename(backup / "previous-env")
        if errors:
            raise UpdateError(f"復元未完了。バックアップ {backup}: {errors}") from exc
        raise UpdateError(f"更新に失敗したため元に戻しました: {exc}") from exc


def apply(info: dict) -> Path:
    runtime = _repo_root() / ".runtime"
    runtime.mkdir(exist_ok=True)
    if runtime.resolve() != runtime or (runtime / "update-backup").resolve() != runtime / "update-backup":
        raise UpdateError(".runtime がリンクになっています。")
    lock = runtime / "update.lock"
    with lock.open("x"):
        pass
    try:
        with tempfile.TemporaryDirectory(dir=runtime) as work:
            archive = Path(work) / "update.zip"
            asset = info["asset"]
            _download(asset["url"], asset["sha256"], archive)
            stage = Path(work) / "stage"
            files = _stage(archive, stage, info)
            backup = runtime / "update-backup" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            _install(stage, files, backup)
            return backup
    finally:
        lock.unlink(missing_ok=True)


def _main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    info = check()
    if args.check:
        print(json.dumps(info, ensure_ascii=False))
        return int(bool(info["error"]))
    print("現在のバージョン:", info["current_version"])
    if info["error"]:
        print(info["error"])
        return 1
    if not info["update_available"]:
        print("新しい安定版はありません。")
        return 0
    print("更新元:", info["repository"], "最新版:", info["latest_version"])
    print(info["release_notes"])
    print("REAPER と MCP サーバを終了してから実行してください。")
    if input("更新しますか？ [y/N] ").strip().lower() != "y":
        return 0
    try:
        print("更新完了。バックアップ:", apply(info))
    except Exception as exc:
        print(f"更新エラー: {exc}")
        return 1
    print("REAPER と AI アプリを再起動してください。")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
