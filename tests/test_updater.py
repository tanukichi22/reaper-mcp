"""``scripts/update.py`` の更新コアの検証。実ネットワーク・実インストールには触れない。

``_repo_root`` / ``_http_get`` / ``_download`` / ``_reinstall_deps`` / ``_smoke_test`` を
monkeypatch して、一時ディレクトリ（tmp_path）の上で fake リリースと失敗ロールバックを
確かめる。本物の .venv / .runtime / プロジェクト本体には一切書き込まない。

標準ライブラリ（json / zipfile / hashlib）だけで fake 配布物を作る。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


def _load():
    spec = importlib.util.spec_from_file_location("updater", REPO / "scripts" / "update.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


upd = _load()


# ---------------------------------------------------------------------------
# fake 配布物づくり
# ---------------------------------------------------------------------------

def _sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _make_zip(entries: dict[str, bytes]) -> bytes:
    """ZIP を作ってバイト列で返す。"""
    import io

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


@pytest.fixture
def fake_root(tmp_path, monkeypatch):
    root = tmp_path / "日本語 Test"
    root.mkdir()
    monkeypatch.setattr(upd, "_repo_root", lambda: root)
    monkeypatch.setattr(upd, "_smoke_test", lambda: None)
    (root / ".reaper-mcp-local").touch()
    (root / ".venv").mkdir()
    (root / ".venv/keep").write_text("before")
    (root / "cache").mkdir()
    (root / "cache/models").write_text("keep")
    (root / "AI_CONNECT.txt").write_text("keep")
    for name, data in files("0.6.0", "old").items():
        dest = root / name
        dest.parent.mkdir(exist_ok=True, parents=True)
        dest.write_bytes(data)
    return root


def files(version="0.7.0", module="new", deps=False):
    source = {name: b"ok" for name in upd.REQUIRED}
    source[f"src/reaper_mcp/{module}.py"] = b"pass"
    source["pyproject.toml"] = (
        f'[project]\nname="reaper-mcp"\nversion="{version}"\n'
        + ('dependencies=["test"]\n' if deps else '')
    ).encode()
    source[upd.MANIFEST] = json.dumps(sorted(source)).encode()
    source[upd.REPO_FILE] = b"sample/project"
    return source


def release(monkeypatch, entries=None, tag="v0.7.0", digest=None):
    import io
    payload = _make_zip({"Reaper_MCP/" + k: v for k, v in (entries or files()).items()})
    data = dict(tag_name=tag, body="更新内容", assets=[dict(
        name=upd.ASSET_NAME, digest=digest if digest is not None else "sha256:" + _sha256(payload),
        browser_download_url=f"https://github.com/sample/project/releases/download/{tag}/{upd.ASSET_NAME}",
    )])
    monkeypatch.setattr(upd, "_http_get", lambda url: data)
    monkeypatch.setattr(upd.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(payload))
    return upd.check()


@pytest.mark.parametrize("value", ["", "../example", "https://github.com/foo/bar", "x/y/z"])
def test_no_remote(fake_root, monkeypatch, value):
    (fake_root / upd.REPO_FILE).write_text(value)
    monkeypatch.setattr(upd, "_http_get", lambda url: pytest.fail("unexpected request"))
    info = upd.check()
    assert info["current_version"] == "0.6.0" and info["error"]


@pytest.mark.parametrize("tag", ["v0.6.0", "v0.5.0", "v0.7.1-beta"])
def test_no_downgrade(fake_root, monkeypatch, tag):
    assert not release(monkeypatch, tag=tag)["update_available"]


def test_update(fake_root, monkeypatch):
    info = release(monkeypatch)
    assert info["release_notes"] == "更新内容" and info["update_available"]
    backup = upd.apply(info)
    assert upd._project(fake_root)["version"] == "0.7.0"
    assert upd._project(backup)["version"] == "0.6.0"
    assert (fake_root / "src/reaper_mcp/new.py").is_file()
    assert not (fake_root / "src/reaper_mcp/old.py").exists()
    assert (fake_root / "AI_CONNECT.txt").read_text() == "keep"
    assert (fake_root / "cache/models").read_text() == "keep"


@pytest.mark.parametrize("deps", [True, False])
def test_rollback(fake_root, monkeypatch, deps):
    def fail():
        if deps:
            (fake_root / ".venv/keep").write_text("bad")
            (fake_root / ".venv/new").touch()
        raise RuntimeError("failure")
    monkeypatch.setattr(upd, "_reinstall_deps" if deps else "_smoke_test", fail)
    with pytest.raises(upd.UpdateError, match="元に戻しました"):
        upd.apply(release(monkeypatch, files(deps=deps)))
    assert upd._project(fake_root)["version"] == "0.6.0"
    assert not (fake_root / "src/reaper_mcp/new.py").exists()
    assert (fake_root / "src/reaper_mcp/old.py").is_file()
    assert (fake_root / ".venv/keep").read_text() == "before"
    assert not (fake_root / ".venv/new").exists()


def test_digest(fake_root, monkeypatch):
    assert release(monkeypatch, digest="")["error"]
    with pytest.raises(upd.UpdateError, match="SHA256"):
        upd.apply(release(monkeypatch, digest="sha256:" + "0"*64))


@pytest.mark.parametrize("key", ["../escaped", "cache/models", "C:/name", "src/reaper_mcp/../../user.py",
                                 "src/reaper_mcp/CON.py", ".venv/keep", "AI_CONNECT.txt"])
def test_forbidden_zip_paths(fake_root, monkeypatch, key):
    with pytest.raises(upd.UpdateError):
        upd.apply(release(monkeypatch, files() | {key: b"bad"}))
    assert upd._project(fake_root)["version"] == "0.6.0"


def test_wrong_version(fake_root, monkeypatch):
    with pytest.raises(upd.UpdateError):
        upd.apply(release(monkeypatch, files("0.9.0")))


def test_git_checkout_refused(fake_root, monkeypatch):
    (fake_root / ".git").mkdir()
    with pytest.raises(upd.UpdateError, match="開発用"):
        upd.apply(release(monkeypatch))
    assert upd._project(fake_root)["version"] == "0.6.0"


def test_cli_unconfigured(tmp_path):
    import subprocess
    import sys
    import shutil

    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy2(REPO / "scripts/update.py", scripts)
    shutil.copy2(REPO / "pyproject.toml", tmp_path)
    cmd = [sys.executable, "-I", str(scripts / "update.py"), "--check"]
    proc = subprocess.run(cmd, capture_output=True, encoding="utf-8")
    assert proc.returncode == 1
    assert "未設定" in json.loads(proc.stdout)["error"]


def test_real_package_is_updatable(tmp_path):
    import os
    import subprocess
    import re
    import sys
    import tomllib

    repo = "demo/test"
    subprocess.run([sys.executable, str(REPO / "scripts/build_release.py"),
                    "--out", str(tmp_path), "--repo", repo], check=True,
                   env={**os.environ, "PYTHONUTF8": "0", "PYTHONIOENCODING": "cp1252"})
    version = tomllib.loads((REPO / "pyproject.toml").read_text("utf-8"))["project"]["version"]
    files = upd._stage(tmp_path / upd.ASSET_NAME, tmp_path / "stage",
                       {"repository": repo, "latest_version": version})
    assert "src/reaper_mcp/tools/_update.py" in files
    assert "docs/MIX-ANALYSIS.md" in files
    readme = (tmp_path / "stage/README.md").read_text("utf8")
    assert "](docs/MIX-ANALYSIS.md)" in readme
    for target in re.findall(r"\]\(([^):#]+\.md)(?:#[^)]*)?\)", readme):
        assert target in files
    assert (tmp_path / "stage" / upd.REPO_FILE).read_text("utf8").strip() == repo
