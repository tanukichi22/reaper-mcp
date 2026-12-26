"""Windows PowerShell で PATH 上の uv.exe が複数ある場合の回帰テスト。"""

import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.skipif(sys.platform != "win32", reason="Windows installer")
def test_finds_first_path_hit(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts" / "install.ps1"
    candidates = [tmp_path / name for name in ("first uv", "second uv")]
    for folder in candidates:
        folder.mkdir()
        (folder / "uv.exe").touch()  # DryRun は実行せず、検出だけ行う。
    env = os.environ.copy()
    env["PATH"] = os.pathsep.join([*map(str, candidates), env["PATH"]])
    ps = Path(os.environ["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    proc = subprocess.run(
        [ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", script, "-DryRun", "-InstallTranscribe"],
        env=env, cwd=tmp_path, capture_output=True, encoding="utf-8", errors="replace",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    lines = [line.strip() for line in proc.stdout.splitlines() if "[OK] uv:" in line]
    assert lines == [f"[OK] uv: {candidates[0] / 'uv.exe'}"]
