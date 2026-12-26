"""プロファイル（L3）のテスト。

ツールを足したのに profiles.py に書き忘れると、**どのプロファイルにも出ないツール**ができる
（full でしか見えない）。テストが無いと誰も気づかないので、ここで縛る。
"""

from __future__ import annotations

import asyncio

import pytest

from reaper_mcp import cli
from reaper_mcp.profiles import BASE_TOOLS, FULL, PROFILES, resolve_profile
from reaper_mcp.server import build_server
from reaper_mcp.tools.registry import registered_tools
from tests.fakes import FakeTransport


def run(coro):
    return asyncio.run(coro)


def _listed(**kw) -> set[str]:
    return {t.name for t in run(build_server(FakeTransport(), **kw).list_tools())}


def _regular() -> set[str]:
    return {s.name for s in registered_tools() if not s.opt_in}


def _visible() -> set[str]:
    """依存が足りて実際に出るツール。[transcribe] が無いと analyze_song は落ちる。"""
    return {s.name for s in registered_tools() if not s.opt_in and s.available}


class TestTable:
    def test_every_name_is_a_real_tool(self):
        known = {s.name for s in registered_tools()}
        for profile, names in PROFILES.items():
            assert set(names) <= known, f"{profile}: 存在しないツール {set(names) - known}"
        assert set(BASE_TOOLS) <= known

    def test_every_tool_belongs_somewhere(self):
        """足したツールを profiles.py に書き忘れると full でしか見えなくなる。"""
        placed = set(BASE_TOOLS).union(*PROFILES.values())
        orphans = _regular() - placed
        assert not orphans, f"どのプロファイルにも入っていない: {sorted(orphans)}。profiles.py に足してください"

    def test_opt_in_tools_are_not_in_profiles(self):
        opt_in = {s.name for s in registered_tools() if s.opt_in}
        assert opt_in == {"reaper_eval"}
        assert not opt_in & set().union(*PROFILES.values()), "脱出ハッチはフラグでだけ出す"

    def test_no_duplicates_inside_a_profile(self):
        for profile, names in PROFILES.items():
            assert len(names) == len(set(names)), profile

    def test_each_workflow_is_smaller_than_full(self):
        """そもそも絞れていなければプロファイルの意味がない。"""
        full = len(_regular())
        for profile in PROFILES:
            assert len(resolve_profile(profile)) < full * 0.75, profile


class TestResolve:
    def test_full_means_no_filter(self):
        assert resolve_profile(FULL) is None
        assert resolve_profile(None) is None

    def test_base_tools_are_always_in(self):
        for profile in PROFILES:
            assert set(BASE_TOOLS) <= resolve_profile(profile)

    def test_profiles_combine(self):
        both = resolve_profile("compose,deliver")
        assert set(PROFILES["compose"]) <= both and set(PROFILES["deliver"]) <= both

    def test_the_p1_goal_needs_two_profiles(self):
        """「ベースラインを作って、EQ 入れて、-6dB にして、書き出して」。

        代表的な依頼が 1 つのプロファイルに収まらない。組み合わせを許す理由。
        """
        needed = {"add_track", "write_midi", "add_fx", "set_track", "render"}
        assert not needed <= resolve_profile("compose")
        assert needed <= resolve_profile("compose,deliver")

    def test_spelling_is_forgiving(self):
        assert resolve_profile(" Compose , DELIVER ,") == resolve_profile("compose,deliver")

    def test_full_inside_a_combination_wins(self):
        assert resolve_profile("mix,full") is None

    def test_unknown_profile_lists_the_choices(self):
        with pytest.raises(ValueError) as caught:
            resolve_profile("mastering")
        message = str(caught.value)
        assert "mastering" in message
        assert all(name in message for name in (*PROFILES, FULL))

    @pytest.mark.parametrize("spec", ["", " , "])
    def test_empty_profile_is_refused(self, spec):
        with pytest.raises(ValueError, match="空"):
            resolve_profile(spec)


class TestServer:
    def test_full_lists_every_regular_tool(self):
        assert _listed() == _visible()

    @pytest.mark.parametrize("profile", list(PROFILES))
    def test_profile_lists_exactly_its_tools(self, profile):
        assert _listed(profile=profile) == set(BASE_TOOLS) | (set(PROFILES[profile]) & _visible())

    def test_read_only_narrows_a_profile_further(self):
        listed = _listed(profile="mix", read_only=True)
        assert listed == {
            "ping", "get_project_state", "read_notes", "find_fx", "analyze_audio",
            "analyze_track", "analyze_masking", "analyze_stereo",
            "analyze_dynamics", "detect_clipping", "check_for_updates",
        }

    def test_unknown_profile_stops_the_server(self):
        with pytest.raises(ValueError, match="知らないプロファイル"):
            build_server(FakeTransport(), profile="mastering")

    def test_resource_is_served_in_every_profile(self):
        mcp = build_server(FakeTransport({"track_count": 0, "tracks": []}), profile="deliver")
        uris = {str(r.uri) for r in run(mcp.list_resources())}
        assert "reaper://project/state" in uris


class TestInstructions:
    """一覧に無いツールを説明文で勧めると、LLM はそれを呼びに行って失敗する。"""

    def _text(self, **kw) -> str:
        return build_server(FakeTransport(), **kw).instructions or ""

    def test_full_keeps_every_paragraph(self):
        text = self._text()
        for phrase in ("reaper://project/state", "C3 = 60", "list_items", "find_fx", "表示値", "undo ブロック"):
            assert phrase in text, phrase
        from reaper_mcp.transcribe import available

        if available():
            assert "analyze_song" in text
        else:
            assert "analyze_song" not in text

    def test_deliver_does_not_advertise_missing_tools(self):
        text = self._text(profile="deliver")
        assert "reaper://project/state" in text
        for tool in ("find_fx", "write_midi", "add_item", "add_fx", "set_tempo"):
            assert tool not in text, f"deliver に無い {tool} を説明文が勧めている"

    def test_read_only_drops_the_undo_paragraph(self):
        assert "undo ブロック" not in self._text(read_only=True)

    def test_every_section_is_reachable(self):
        """どのツール構成でも出ない段落は、書き間違えたツール名を指している。"""
        from reaper_mcp.server import _SECTIONS, _WRITES

        known = {s.name for s in registered_tools()}
        for trigger, _ in _SECTIONS:
            if isinstance(trigger, frozenset):
                assert trigger & known, f"存在しないツールに紐づいた段落: {sorted(trigger)}"
            elif isinstance(trigger, tuple):
                assert set(trigger) <= known, f"存在しないツールを含む段落: {sorted(set(trigger) - known)}"
            else:
                assert trigger in (None, _WRITES)

    def test_mix_does_not_tell_the_model_to_render(self):
        """mix には analyze_audio があって render が無い。「先に render して」は書かない。"""
        mix = self._text(profile="mix")
        assert "compare" in mix
        assert "render" not in mix
        assert "render で書き出し" in self._text(profile="deliver")
        assert "render で書き出し" not in self._text(allow_render=False)

    def test_analysis_paragraph_follows_the_tool(self):
        assert "analyze_audio" not in self._text(profile="compose")
        assert "analyze_audio" in self._text()

    def test_transcribe_paragraph_follows_the_tool(self):
        mix = self._text(profile="mix")
        assert "analyze_song" not in mix
        from reaper_mcp.transcribe import available

        compose = self._text(profile="compose")
        if available():
            assert "analyze_song" in compose
            assert "get_part" in compose
        else:
            assert "analyze_song" not in compose


class TestCli:
    def test_tools_lists_a_profile(self, capsys):
        assert cli.main(["tools", "--profile", "deliver"]) == 0
        out = capsys.readouterr().out
        assert "W!  render" in out
        assert "R   analyze_audio" in out
        assert "R   check_for_updates" in out
        assert "W-  project" in out
        assert "write_midi" not in out
        assert "10 ツール" in out

    def test_tools_shows_eval_only_with_the_flag(self, capsys):
        cli.main(["tools"])
        assert "reaper_eval" not in capsys.readouterr().out
        cli.main(["tools", "--allow-eval"])
        assert "reaper_eval" in capsys.readouterr().out

    def test_unknown_profile_exits_with_2(self, capsys):
        assert cli.main(["tools", "--profile", "mastering"]) == 2
        assert "知らないプロファイル" in capsys.readouterr().err

    def test_tools_explains_hidden_transcribe(self, capsys):
        from reaper_mcp.transcribe import available

        assert cli.main(["tools", "--profile", "compose"]) == 0
        out = capsys.readouterr().out
        listed = out.split("ツール", 1)[0]
        if available():
            assert "analyze_song" in listed
            assert "get_part" in listed
        else:
            assert "R   analyze_song" not in listed
            assert "[transcribe]" in out
            assert "--torch-backend=auto" in out
