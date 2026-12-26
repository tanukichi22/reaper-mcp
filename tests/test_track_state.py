"""センドのチャンネル・トラックテンプレート・フリーズ。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

pytest.importorskip("lupa", reason="lupa（組み込み Lua）が必要")

from reaper_mcp.core import tracktemplate  # noqa: E402
from reaper_mcp.ops import plugin as plugin_ops  # noqa: E402
from reaper_mcp.ops import snapshot as snapshot_ops  # noqa: E402
from reaper_mcp.ops import template as template_ops  # noqa: E402
from reaper_mcp.ops import track as track_ops  # noqa: E402
from reaper_mcp.server import build_server  # noqa: E402
from reaper_mcp.transport.base import LuaError  # noqa: E402
from tests.fakes import FakeTransport  # noqa: E402
from tests.test_bridge_lua import Bridge, BridgeTransport, _tracks  # noqa: E402


@pytest.fixture
def bridge(tmp_path) -> Bridge:
    return Bridge(tmp_path)


class TestChannels:
    @pytest.mark.parametrize("text, value, need", [
        ("1/2", 0, 2), ("3/4", 2, 4), (" 2 / 3 ", 1, 4), ("3", 1026, 4), ("4", 1027, 4), ("127/128", 126, 128)])
    def test_parse(self, text, value, need):
        assert track_ops.parse_channels(text, "src_channels") == value
        assert track_ops._channels_needed(value) == need

    @pytest.mark.parametrize("bad", ["", "0", "1/3", "4/3", "128/129", "129", 3, True, "a"])
    def test_refusals(self, bad):
        with pytest.raises(ValueError, match="src_channels"):
            track_ops.parse_channels(bad, "src_channels")

    def test_both_ends_are_raised_and_reported(self, bridge: Bridge):
        bridge.add_track("Kit")
        bridge.add_track("Snare")
        result = track_ops.route(BridgeTransport(bridge), "Kit", "Snare", src_channels="5/6", dst_channels="3")
        send = result["sends"][0]
        assert (send["source_channels"], send["dest_channels"]) == ("5/6", "3")
        assert sorted((r["track"], r["from"], r["to"]) for r in result["channels_raised"]) == [
            ("Kit", 2, 6), ("Snare", 2, 4)]
        again = track_ops.route(BridgeTransport(bridge), "Kit", "Snare", src_channels="1/2")
        assert again["sends"][0]["created"] is False and "channels_raised" not in again
        assert _tracks(bridge)[0]["I_NCHAN"] == 6, "減らさない"

    def test_with_sidechain(self, bridge: Bridge):
        bridge.add_track("Kick", nchan=4)
        bridge.add_track("Bass")
        result = track_ops.route(BridgeTransport(bridge), "Kick", "Bass", src_channels="3/4", sidechain=True)
        assert result["sends"][0]["source_channels"] == "3/4"
        assert result["sidechain"]["nchan"] == [2, 4]

    @pytest.mark.parametrize("kwargs", [
        {"src_channels": "1/2", "midi_only": True}, {"dst_channels": "3/4", "sidechain": True},
        {"src_channels": "1/2", "remove": True}])
    def test_combinations_refused(self, kwargs):
        with pytest.raises(ValueError):
            track_ops.route(FakeTransport(), "a", "b", **kwargs)

    def test_old_snapshots_do_not_report_a_difference(self):
        old = {"dest_guid": "g", "dest": "B", "dest_channels": "1/2"}
        assert snapshot_ops._diff_sends([old], [{**old, "source_channels": "1/2"}], {}) == {}
        changed = snapshot_ops._diff_sends(
            [{**old, "source_channels": "1/2"}], [{**old, "source_channels": "3/4"}], {})
        assert changed["changed"][0]["source_channels"] == ["1/2", "3/4"]


KIT = """\
<TRACK
NAME "Kit Bus"
ISBUS 1 1
>
<TRACK
NAME Snare
ISBUS 0 0
<FXCHAIN
BYPASS 0 0 0
<VST "VST: {name}" {file} 0 "" 1<>
AAAA
>
>
>
<TRACK
NAME Room
ISBUS 2 -1
AUXRECV 1 0 1 0 0 0 0 0 0 -1:U 0 -1 ''
>
"""


@pytest.fixture
def kit(bridge: Bridge) -> Bridge:
    root = Path(str(bridge.eval("_R.GetResourcePath()"))) / "TrackTemplates" / "drums"
    root.mkdir(parents=True)
    (root / "kit.RTrackTemplate").write_text(KIT.format(name="Renamed", file="reaeq.dll"), encoding="utf-8")
    (root / "bad.RTrackTemplate").write_text(KIT.format(name="Nope (X)", file="nope.dll"), encoding="utf-8")
    (root / "wav.RTrackTemplate").write_text(
        '<TRACK\nNAME W\n<ITEM\n<SOURCE WAVE\nFILE "gone.wav"\n>\n>\n>\n', encoding="utf-8")
    return bridge


class TestTemplate:
    @pytest.fixture(autouse=True)
    def installed(self, monkeypatch):
        monkeypatch.setattr(template_ops, "installed_idents",
                            lambda tr: [("VST: ReaEQ (Cockos)", "C:\\R\\reaeq.dll")])

    def add(self, bridge, *args, **kwargs):
        return template_ops.add_from_template(BridgeTransport(bridge), *args, **kwargs)

    def names(self, bridge):
        return [t["name"] for t in _tracks(bridge)]

    def test_all_tracks_with_folder_and_send(self, kit: Bridge):
        result = self.add(kit, "kit")
        assert result["template"] == "drums/kit" and result["count"] == 3
        assert self.names(kit) == ["Kit Bus", "Snare", "Room"], "目印のトラックは残らない"
        assert [t["I_FOLDERDEPTH"] for t in _tracks(kit)] == [1, 0, -1]
        assert _tracks(kit)[1]["sends"][1]["dest"]["name"] == "Room"

    def test_goes_after_a_closed_folder_and_keeps_the_selection(self, kit: Bridge):
        kit.add_track("P", depth=1, selected=True)
        kit.add_track("C", depth=-1)
        self.add(kit, "kit")
        assert self.names(kit) == ["P", "C", "Kit Bus", "Snare", "Room"]
        assert [bool(t["selected"]) for t in _tracks(kit)] == [True, False, False, False, False]

    def test_names_and_position(self, kit: Bridge):
        kit.add_track("Last")
        result = self.add(kit, "drums/kit", ["B", "S", "R"], at=0)
        assert self.names(kit) == ["B", "S", "R", "Last"]
        assert [t["index"] for t in result["tracks"]] == [0, 1, 2]

    def test_name_clash_changes_nothing(self, kit: Bridge):
        kit.add_track("snare")
        with pytest.raises(LuaError, match="既にあります"):
            self.add(kit, "kit")
        assert self.names(kit) == ["snare"]

    @pytest.mark.parametrize("template, name, message", [
        ("bad", None, "Nope"), ("wav", None, "gone.wav"), ("kit", ["a"], "3 本"), ("kit", ["a", "A", "b"], "同じ名前"),
        ("ki", None, "候補: drums/kit"), ("zzz", None, "保存済み"), ("", None, "template")])
    def test_refused_before_opening(self, kit: Bridge, template, name, message):
        with pytest.raises(ValueError, match=message):
            self.add(kit, template, name)
        assert self.names(kit) == []

    def test_shown_in_the_plugin_menu(self, kit: Bridge):
        menu = plugin_ops.find_fx(BridgeTransport(kit))
        assert [t["name"] for t in menu["templates"]] == ["drums/bad", "drums/kit", "drums/wav"]
        assert menu["templates"][1]["tracks"] == ["Kit Bus", "Snare", "Room"]
        assert plugin_ops.find_fx(BridgeTransport(kit), query="room")["templates"][0]["name"] == "drums/bad"


def test_plugin_matching_by_name_file_or_ident():
    T = tracktemplate.TemplateFx
    info = tracktemplate.TemplateInfo("x", Path("x"), fx=(
        T("VST: Mine", "VST", "FabFilter Pro-Q 3.vst3"), T("JS: loser/3BandEQ", "JS", "loser/3BandEQ"),
        T("CLAP: A (B)", "CLAP", "com.a.b"), T("JS: other/3BandEQ", "JS", "other/3BandEQ")))
    have = [("VST3: Pro-Q 3 (FabFilter)", "C:\\V\\FabFilter Pro-Q 3.vst3<12"),
            ("JS: 3-Band EQ", "loser/3bandeq"), ("CLAP: A (B)", "C:/a.clap")]
    assert tracktemplate.missing_fx(info, have) == ["JS: other/3BandEQ"]


class TestFreeze:
    def run(self, bridge, track, freeze=True):
        return track_ops.freeze_tracks(BridgeTransport(bridge), track, freeze)

    @pytest.fixture
    def song(self, bridge: Bridge) -> Bridge:
        lead = bridge.add_track("Lead", selected=True)
        bridge.add_track("Bus")
        bridge.add_track("Empty")
        bridge.add_audio_item(lead, 0.0, 1.0, bridge.add_media("D:/a.wav", length=1.0))
        track_ops.route(BridgeTransport(bridge), "Lead", "Bus")
        return bridge

    def test_freeze_and_back(self, song: Bridge):
        result = self.run(song, ["Lead", "Bus", "Empty"])
        assert [t["name"] for t in result["tracks"]] == ["Lead", "Bus"]
        assert all(t["frozen"] for t in result["tracks"])
        assert result["tracks"][0]["files"] == ["D:/freeze/Lead.wav"]
        assert result["skipped"][0]["reason"] == "鳴るアイテムがありません"
        assert [bool(t["selected"]) for t in _tracks(song)] == [True, False, False]
        assert self.run(song, "Lead")["skipped"][0]["reason"] == "既にフリーズされています"
        back = self.run(song, ["Lead", "Bus", "Empty"], False)
        assert back["count"] == 2 and "frozen" not in back["tracks"][0]
        assert back["skipped"][0]["reason"] == "フリーズされていません"

    def test_background_reaper_does_not_freeze_silence(self, song: Bridge):
        song.fake.go_background()
        result = self.run(song, "Lead")
        assert int(song.fake.state.offline_at_render) == 0
        assert "warnings" not in result and "offline" not in result

    def test_freeze_reports_media_that_stays_offline(self, song: Bridge):
        song.fake.go_background("0")
        assert "a.wav" in self.run(song, "Lead")["warnings"][0]

    @pytest.mark.parametrize("silence", ["track", "item", "send"])
    def test_a_bus_that_gets_no_sound_is_skipped(self, song: Bridge, silence):
        """鳴らないトラックで実行すると、本物はダイアログを出して止まる。"""
        lead = _tracks(song)[0]
        target = {"track": lead, "item": lead["items"][1], "send": lead["sends"][1]}[silence]
        target["B_MUTE"] = 1
        assert self.run(song, "Bus")["count"] == 0

    def test_folder_parent_hears_children_unless_cut(self, bridge: Bridge):
        bridge.add_track("P", depth=1)
        child = bridge.add_track("C", depth=-1)
        bridge.add_audio_item(child, 0.0, 1.0, bridge.add_media("D:/a.wav", length=1.0))
        child["B_MAINSEND"] = 0
        assert self.run(bridge, "P")["count"] == 0
        child["B_MAINSEND"] = 1
        assert self.run(bridge, "P")["count"] == 1

    def test_multichannel_tracks_keep_their_channels(self, song: Bridge):
        _tracks(song)[0]["I_NCHAN"] = 4
        self.run(song, ["Lead", "Bus"])
        assert [t["freezes"][1]["cmd"] for t in _tracks(song)[:2]] == [40877, 41223]

    def test_stacked_freezes_come_off_together(self, song: Bridge):
        for _ in range(2):
            song.eval("(function() _R.SetOnlyTrackSelected(_R.GetTrack(0,0)); _R.Main_OnCommand(41223,0) return 1 end)()")
        assert self.run(song, "Lead", False)["count"] == 1
        assert len(_tracks(song)[0]["freezes"]) == 0


class TestTools:
    def invoke(self, name, args):
        asyncio.run(build_server(FakeTransport()).call_tool(name, args))

    def test_arguments_arrive(self, monkeypatch):
        seen = []
        for module, name in ((track_ops, "route"), (track_ops, "freeze_tracks"),
                             (template_ops, "add_from_template")):
            monkeypatch.setattr(module, name, lambda *a, _n=name, **k: seen.append((_n, a[1:], k)) or {})
        self.invoke("route", {"src": "a", "dest": "b", "src_channels": "3/4", "dst_channels": "1"})
        self.invoke("set_track", {"track": "a", "freeze": False})
        self.invoke("add_track", {"template": "kit", "name": "x", "at": 2})
        assert seen[0][2]["src_channels"] == "3/4" and seen[0][2]["dst_channels"] == "1"
        assert seen[1] == ("freeze_tracks", ("a", False), {})
        assert seen[2] == ("add_from_template", ("kit", "x"), {"at": 2})

    @pytest.mark.parametrize("name, args", [
        ("set_track", {"track": "a", "freeze": True, "mute": False}),
        ("add_track", {"template": "kit", "count": 2})])
    def test_combinations_refused(self, name, args):
        with pytest.raises(Exception, match="一緒に指定できません"):
            self.invoke(name, args)
