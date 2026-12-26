"""プロジェクト操作のテスト。

fake REAPER は `Main_SaveProject` / `Main_SaveProjectEx` / `Main_openProject` を
まだ持たないので、「実際に開く・保存する」経路は
REAPER の実機で確かめる。ここでは Python 側で保証できることだけを縛る:

* action の検証・path の必須検査（.rpp 絶対パスでなければ失敗）
* save_as は既存ファイルを上書きしない・open は存在しないパスを開かない
* open / new の未保存ガードは**同じチャンク内**で行う（往復を増やさない）
* 生成した Lua が正しい API（EnumProjects / Main_SaveProject / Main_SaveProjectEx /
  Main_openProject / Main_OnCommand）を呼び、undo ブロックを作らない
* ツールがプロファイルに出る・--read-only で出ない
"""

from __future__ import annotations

import os

import pytest

from reaper_mcp.ops import project as project_ops
from reaper_mcp.profiles import BASE_TOOLS
from reaper_mcp.tools.registry import registered_tools
from tests.fakes import FakeTransport, ScriptedTransport

# os.path.exists を monkeypatch して、実ファイルに依存せず存在有無を切り替える。
ABS_RPP = os.path.abspath("song.rpp")


def _exists(answer: bool):
    return lambda _p: answer


class TestGuards:
    def test_unknown_action_is_refused(self):
        with pytest.raises(ValueError, match="未知の action"):
            project_ops.project(FakeTransport(), "delete")

    def test_action_must_be_a_string(self):
        with pytest.raises(ValueError, match="action"):
            project_ops.project(FakeTransport(), None)

    def test_save_as_requires_path(self):
        with pytest.raises(ValueError, match="path を指定"):
            project_ops.project(FakeTransport(), "save_as")

    def test_open_requires_path(self):
        with pytest.raises(ValueError, match="path を指定"):
            project_ops.project(FakeTransport(), "open", path=None)

    def test_empty_path_is_refused(self):
        with pytest.raises(ValueError, match="空でない文字列"):
            project_ops.project(FakeTransport(), "open", path="   ")

    def test_relative_path_is_refused(self):
        """相対パスは受け付けない（曖昧さと余分な解決の往復を排除するため）。"""
        tr = FakeTransport()
        with pytest.raises(ValueError, match="絶対パス"):
            project_ops.project(tr, "open", path="song.rpp")
        assert tr.calls == []

    def test_non_rpp_path_is_refused(self):
        tr = FakeTransport()
        with pytest.raises(ValueError, match=r"\.rpp"):
            project_ops.project(tr, "open", path=os.path.abspath("song.txt"))
        assert tr.calls == []

    def test_open_rejects_nonexistent(self, monkeypatch):
        """存在しないパスは REAPER を呼ばずに止める。"""
        monkeypatch.setattr(os.path, "exists", _exists(False))
        tr = FakeTransport()
        with pytest.raises(ValueError, match="見つかりません"):
            project_ops.project(tr, "open", path=ABS_RPP)
        assert tr.calls == []

    def test_save_as_rejects_existing_file(self, monkeypatch):
        """save_as は既存ファイルを上書きしない。"""
        monkeypatch.setattr(os.path, "exists", _exists(True))
        tr = FakeTransport()
        with pytest.raises(ValueError, match="既に存在"):
            project_ops.project(tr, "save_as", path=ABS_RPP)
        assert tr.calls == []


    @pytest.mark.parametrize("tab", [None, "  ", -1, True, 1.5])
    def test_switch_requires_a_valid_tab(self, tab):
        tr = FakeTransport()
        with pytest.raises(ValueError, match="tab"):
            project_ops.project(tr, "switch", tab=tab)
        assert tr.calls == []

    def test_tab_is_refused_for_other_actions(self):
        """黙って無視すると、前面の別のプロジェクトを保存してしまう。"""
        tr = FakeTransport()
        with pytest.raises(ValueError, match="switch"):
            project_ops.project(tr, "save", tab="song")
        assert tr.calls == []


class TestOneCallPerAction:
    """1 action = 1 往復。未保存ガードも事前の往復を挟まない。"""

    def test_save_makes_one_call_with_no_undo(self):
        tr = ScriptedTransport([[{"saved": True, "path": "C:/x.rpp",
                                  "name": "x", "dirty": False}]])
        r = project_ops.project(tr, "save")
        assert len(tr.calls) == 1
        assert tr.calls[-1]["undo"] is None
        assert r["saved"] is True

    def test_save_as_makes_one_call_with_no_undo(self, monkeypatch):
        monkeypatch.setattr(os.path, "exists", _exists(False))
        tr = ScriptedTransport([[{"saved": True, "path": ABS_RPP,
                                  "name": "song", "dirty": False}]])
        r = project_ops.project(tr, "save_as", path=ABS_RPP)
        assert len(tr.calls) == 1
        assert tr.calls[-1]["undo"] is None
        assert r["saved"] is True

    def test_open_makes_one_call_with_no_undo(self, monkeypatch):
        monkeypatch.setattr(os.path, "exists", _exists(True))
        tr = ScriptedTransport([[{"opened": True, "path": ABS_RPP,
                                  "name": "song", "dirty": False}]])
        r = project_ops.project(tr, "open", path=ABS_RPP)
        assert len(tr.calls) == 1
        assert tr.calls[-1]["undo"] is None
        assert r["opened"] is True

    def test_new_makes_one_call_with_no_undo(self):
        tr = ScriptedTransport([[{"opened": True, "path": "",
                                  "name": "", "dirty": False}]])
        r = project_ops.project(tr, "new")
        assert len(tr.calls) == 1
        assert tr.calls[-1]["undo"] is None
        assert r["opened"] is True


class TestLuaGeneration:
    def test_save_uses_enum_projects_and_main_save_project(self):
        tr = ScriptedTransport([[{"saved": True, "path": "C:/x.rpp",
                                  "name": "x", "dirty": False}]])
        project_ops.project(tr, "save")
        lua = tr.calls[-1]["lua"]
        assert 'EnumProjects(-1, "")' in lua
        assert "Main_SaveProject(proj, false)" in lua
        assert "Main_SaveProjectEx" not in lua

    def test_save_as_uses_main_save_project_ex(self, monkeypatch):
        monkeypatch.setattr(os.path, "exists", _exists(False))
        tr = ScriptedTransport([[{"saved": True, "path": ABS_RPP,
                                  "name": "song", "dirty": False}]])
        project_ops.project(tr, "save_as", path=ABS_RPP)
        lua = tr.calls[-1]["lua"]
        assert "Main_SaveProjectEx(proj, " in lua
        assert ", 8)" in lua

    def test_open_uses_main_open_project_with_noprompt(self, monkeypatch):
        monkeypatch.setattr(os.path, "exists", _exists(True))
        tr = ScriptedTransport([[{"opened": True, "path": ABS_RPP,
                                  "name": "song", "dirty": False}]])
        project_ops.project(tr, "open", path=ABS_RPP)
        lua = tr.calls[-1]["lua"]
        assert "Main_openProject" in lua
        assert "Main_openProjectEx" not in lua
        assert '"noprompt:" .. full' in lua

    def test_new_uses_main_on_command_40023(self):
        tr = ScriptedTransport([[{"opened": True, "path": "",
                                  "name": "", "dirty": False}]])
        project_ops.project(tr, "new")
        lua = tr.calls[-1]["lua"]
        assert "Main_OnCommand(40023, 0)" in lua

    def test_open_dirty_guard_is_in_same_chunk(self, monkeypatch):
        """open の未保存ガードは事前の往復ではなく同じチャンク内で行う。"""
        monkeypatch.setattr(os.path, "exists", _exists(True))
        tr = ScriptedTransport([[{"opened": True, "path": ABS_RPP,
                                  "name": "song", "dirty": False}]])
        project_ops.project(tr, "open", path=ABS_RPP)
        assert len(tr.calls) == 1
        lua = tr.calls[-1]["lua"]
        assert "IsProjectDirty(0)" in lua
        assert "未保存の変更" in lua
        assert "Main_openProject" in lua

    def test_new_dirty_guard_is_in_same_chunk(self):
        tr = ScriptedTransport([[{"opened": True, "path": "",
                                  "name": "", "dirty": False}]])
        project_ops.project(tr, "new")
        assert len(tr.calls) == 1
        lua = tr.calls[-1]["lua"]
        assert "IsProjectDirty(0)" in lua
        assert "未保存の変更" in lua
        assert "Main_OnCommand(40023, 0)" in lua

    def test_no_python_brace_leak_in_generated_lua(self, monkeypatch):
        """ops の Lua は f-string を使わない。波括弧のエスケープ漏れを検出する。"""
        monkeypatch.setattr(os.path, "exists", _exists(True))
        tr = ScriptedTransport([[{"opened": True, "path": ABS_RPP,
                                  "name": "song", "dirty": False}]])
        project_ops.project(tr, "open", path=ABS_RPP)
        for call in tr.calls:
            assert "{{" not in call["lua"]
            assert "}}" not in call["lua"]


class TestToolAndProfile:
    def test_project_tool_is_registered_and_in_base(self):
        names = {s.name for s in registered_tools()}
        assert "project" in names
        assert "project" in BASE_TOOLS

    def test_project_is_destructive_not_read_only(self):
        spec = next(s for s in registered_tools() if s.name == "project")
        assert spec.writes is True
        assert spec.annotations.read_only_hint is False
        assert spec.annotations.destructive_hint is True
