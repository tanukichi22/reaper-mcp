"""``doctor`` の案内。導入の仕方に合った次の一手を出す。"""

import json
import time

import pytest

from reaper_mcp import cli
from reaper_mcp.core import autostart


@pytest.fixture
def doctor(tmp_path, monkeypatch, capsys):
    scripts = tmp_path / "REAPER" / "Scripts"
    scripts.mkdir(parents=True)
    mailbox = tmp_path / "mailbox"
    mailbox.mkdir()
    monkeypatch.setattr(cli, "reaper_resource_dirs", lambda: [scripts.parent])
    monkeypatch.setattr(cli, "_print_transcribe_doctor", lambda: None)
    monkeypatch.setattr(cli.project_ops, "ping", lambda transport: {})

    def run(setup, running=None):
        if setup == "folder":
            source = str(cli.BRIDGE_SOURCE.resolve()).replace("\\", "\\\\")
            (scripts / "__startup.lua").write_text(
                f'local __rmcp_bridge = "{source}"\n'
                "if reaper.file_exists(__rmcp_bridge) then dofile(__rmcp_bridge) end\n", "utf-8")
        elif setup in ("copied", "autostart"):
            (scripts / cli.BRIDGE_FILENAME).write_text("", "utf-8")
            if setup == "autostart":
                autostart.enable(scripts, cli.BRIDGE_FILENAME)
        if running:
            (mailbox / "heartbeat").write_text(
                json.dumps({"version": running, "time": time.time()}), "utf-8")
        code = cli.main(["--mailbox", str(mailbox), "doctor"])
        return code, capsys.readouterr().out

    return run


@pytest.mark.parametrize("setup, expected, unexpected", [
    ("folder", "REAPER を起動してください", "install-bridge"),
    ("autostart", "REAPER を起動してください", "install-bridge"),
    ("copied", "アクション一覧", "install-bridge"),
    ("none", "install.bat", "アクション一覧"),
])
def test_未起動の案内は導入の仕方に合わせる(doctor, setup, expected, unexpected):
    code, out = doctor(setup)
    assert code == 1
    assert expected in out and unexpected not in out


@pytest.mark.parametrize("setup, steps", [
    ("folder", ["REAPER を起動し直す"]),
    ("autostart", ["install-bridge", "REAPER を起動し直す"]),
    ("copied", ["install-bridge", "2 回"]),
])
def test_版が違うときの手順は導入の仕方に合わせる(doctor, setup, steps):
    code, out = doctor(setup, running="0.0.1")
    assert code == 0
    assert "想定と違います" in out
    assert [f"{n}. " in out for n in (1, 2)] == [True, len(steps) == 2]
    assert all(step in out for step in steps)
