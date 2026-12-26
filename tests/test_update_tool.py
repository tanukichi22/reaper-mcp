"""L2 更新ツール ``check_for_updates`` の検証。実ネットワークには触れない。

``subprocess.run`` を monkeypatch して、``scripts/update.py --check`` の応答
（JSON / 空 / 非 JSON）を捏造する。本物の GitHub へは一切アクセスしない。
"""

from __future__ import annotations

import json

import pytest

from reaper_mcp.tools import _update
from reaper_mcp.tools.registry import READ_ONLY_OPEN_WORLD, registered_tools


def _spec():
    return next(s for s in registered_tools() if s.name == "check_for_updates")


class TestRegistration:
    def test_tool_is_registered(self):
        assert _spec().name == "check_for_updates"

    def test_read_only_and_open_world(self):
        a = _spec().annotations
        assert a.read_only_hint is True
        assert a.open_world_hint is True

    def test_annotation_reuses_the_constant(self):
        assert _spec().annotations == READ_ONLY_OPEN_WORLD

    def test_in_every_profile_via_base_tools(self):
        from reaper_mcp.profiles import BASE_TOOLS

        assert "check_for_updates" in BASE_TOOLS


class TestSubprocess:
    def test_missing_script(self, monkeypatch):
        monkeypatch.setattr(_update, "_update_script", lambda: __import__("pathlib").Path("__nope__") / "update.py")
        out = _update._check_subprocess()
        assert out["error"]
        assert out["update_available"] is False

    def test_group_returns_distinct_update(self, monkeypatch):
        info = {
            "up_to_date": False,
            "update_available": True,
            "current_version": "0.5.0",
            "latest_version": "0.6.0",
            "latest_tag": "v0.6.0",
            "release_name": "reaper-mcp 0.6.0",
            "release_notes": "更新内容",
            "asset": {"name": "Reaper_MCP_Local.zip", "url": "https://x", "sha256": "a" * 64, "size": 1},
            "error": None,
        }

        class _Proc:
            returncode = 0
            stdout = json.dumps(info, ensure_ascii=False)
            stderr = ""

        monkeypatch.setattr(_update.subprocess, "run", lambda *a, **k: _Proc())
        out = _update._check_subprocess()
        assert out == info

    def test_nonzero_but_valid_json(self, monkeypatch):
        # check() は失敗でも error を返す契約。非 0 でも stdout の JSON を尊重する。
        info = {"error": "GitHub API に到達できません", "update_available": False,
                "current_version": "0.5.0", "latest_version": None, "release_notes": None,
                "up_to_date": False, "latest_tag": None, "release_name": None, "asset": None}

        class _Proc:
            returncode = 1
            stdout = json.dumps(info, ensure_ascii=False)
            stderr = ""

        monkeypatch.setattr(_update.subprocess, "run", lambda *a, **k: _Proc())
        out = _update._check_subprocess()
        assert out["error"] == "GitHub API に到達できません"

    def test_empty_stdout_reports_error(self, monkeypatch):
        class _Proc:
            returncode = 0
            stdout = ""
            stderr = ""

        monkeypatch.setattr(_update.subprocess, "run", lambda *a, **k: _Proc())
        out = _update._check_subprocess()
        assert out["error"]

    def test_non_json_stdout_reports_error(self, monkeypatch):
        class _Proc:
            returncode = 0
            stdout = "not json"
            stderr = ""

        monkeypatch.setattr(_update.subprocess, "run", lambda *a, **k: _Proc())
        out = _update._check_subprocess()
        assert out["error"]

    def test_timeout_reports_error(self, monkeypatch):
        import subprocess

        def _boom(*a, **k):
            raise subprocess.TimeoutExpired(cmd=["x"], timeout=30)

        monkeypatch.setattr(_update.subprocess, "run", _boom)
        out = _update._check_subprocess()
        assert out["error"]
        assert out["update_available"] is False

    def test_unknown_keys_pass_through(self, monkeypatch):
        info = {"error": None, "update_available": True, "current_version": "0.5.0",
                "latest_version": "0.6.0", "release_notes": None, "future_key": "kept"}

        class _Proc:
            returncode = 0
            stdout = json.dumps(info, ensure_ascii=False)
            stderr = ""

        monkeypatch.setattr(_update.subprocess, "run", lambda *a, **k: _Proc())
        out = _update._check_subprocess()
        assert out["future_key"] == "kept"


class TestToolShape:
    def test_return_shape_is_llm_safe(self, monkeypatch):
        info = {"up_to_date": True, "update_available": False, "current_version": "0.6.0",
                "latest_version": "0.6.0", "latest_tag": "v0.6.0", "release_name": "reaper-mcp 0.6.0",
                "release_notes": "安定版", "asset": None, "error": None}

        class _Proc:
            returncode = 0
            stdout = json.dumps(info, ensure_ascii=False)
            stderr = ""

        monkeypatch.setattr(_update.subprocess, "run", lambda *a, **k: _Proc())
        out = _update.check_for_updates(None)  # ctx は使わない
        for key in ("current_version", "latest_version", "update_available",
                    "release_notes", "error"):
            assert key in out
