"""テイク管理・フォルダからのリージョン・書き出しの名前と検査。"""

from __future__ import annotations

import pytest

pytest.importorskip("lupa", reason="lupa（組み込み Lua）が必要")

from reaper_mcp.ops import item as item_ops  # noqa: E402
from reaper_mcp.ops import marker as marker_ops  # noqa: E402
from reaper_mcp.ops import render as render_ops  # noqa: E402
from tests.fakes import FakeTransport  # noqa: E402
from tests.test_bridge_lua import Bridge, _tracks  # noqa: E402


def call(bridge: Bridge, op, *args, ok: bool = True, **kwargs):
    fake = FakeTransport()
    op(fake, *args, **kwargs)
    obj = bridge.round_trip(fake.last_lua, fake.last_undo)
    assert obj["ok"] is ok, obj.get("error")
    return obj["result"] if ok else obj["error"]


def add_takes(bridge: Bridge, track, pos: float, names: list[str], length: float = 1.0):
    item = bridge.add_audio_item(track, pos, length)
    item["take"]["name"] = names[0]
    for name in names[1:]:
        bridge.fake.reaper.AddTakeToMediaItem(item)["name"] = name
    return item


@pytest.fixture
def voice(tmp_path) -> Bridge:
    bridge = Bridge(tmp_path)
    track = bridge.add_track("Voice")
    add_takes(bridge, track, 0.0, ["a_01", "a_02", "a_03"])
    add_takes(bridge, track, 10.0, ["b_01", "b_02"])
    return bridge


def names(bridge):
    return [(i["position"], i["name"]) for i in call(bridge, item_ops.list_items, "Voice")["items"]]


class TestTakes:
    def test_list_shows_every_take(self, voice: Bridge):
        row = call(voice, item_ops.list_items, "Voice")["items"][0]
        assert row["take_count"] == 3
        assert row["takes"] == [{"index": 0, "name": "a_01", "active": True},
                                {"index": 1, "name": "a_02"}, {"index": 2, "name": "a_03"}]

    def test_single_take_items_stay_short(self, voice: Bridge):
        voice.add_audio_item(_tracks(voice)[0], 20.0, 1.0)
        assert "takes" not in call(voice, item_ops.list_items, "Voice")["items"][2]

    def test_partial_name_switches_all_items(self, voice: Bridge):
        result = call(voice, item_ops.edit_item, "Voice", active_take="_02")
        assert [i["name"] for i in result["items"]] == ["a_02", "b_02"]
        assert result["items"][0]["changed"] == ["active_take"]

    def test_other_attributes_go_to_the_new_take(self, voice: Bridge):
        call(voice, item_ops.edit_item, "Voice", 0, active_take=2, name="best")
        takes = call(voice, item_ops.list_items, "Voice")["items"][0]["takes"]
        assert [t["name"] for t in takes] == ["a_01", "a_02", "best"]

    @pytest.mark.parametrize("take, message", [("_03", "ありません"), ("b_0", "ありません"), (2, "ありません")])
    def test_one_item_without_it_changes_nothing(self, voice: Bridge, take, message):
        error = call(voice, item_ops.edit_item, "Voice", active_take=take, ok=False)
        assert message in error and ("a_01" in error or "b_01" in error)
        assert names(voice) == [(0.0, "a_01"), (10.0, "b_01")]

    def test_ambiguous_take_name_is_refused(self, voice: Bridge):
        assert "2 個に一致" in call(voice, item_ops.edit_item, "Voice", 1, active_take="b_", ok=False)

    def test_crop_keeps_the_active_take(self, voice: Bridge):
        call(voice, item_ops.edit_item, "Voice", active_take="_02")
        result = call(voice, item_ops.edit_item, "Voice", takes="crop")
        assert [i["name"] for i in result["items"]] == ["a_02", "b_02"]
        assert all("takes" not in i for i in result["items"])

    def test_explode_in_order(self, voice: Bridge):
        result = call(voice, item_ops.edit_item, "Voice", 0, takes="explode_in_order")
        assert result["processed"] == 1 and result["count"] == 3
        assert names(voice) == [(0.0, "a_01"), (1.0, "a_02"), (2.0, "a_03"), (10.0, "b_01")]
        assert "overlaps" not in result["items"][0]

    def test_explode_reports_running_into_the_next_item(self, voice: Bridge):
        next_item = voice.add_audio_item(_tracks(voice)[0], 2.5, 1.0)
        result = call(voice, item_ops.edit_item, "Voice", 0, takes="explode_in_order")
        assert [i.get("overlaps") for i in result["items"]] == [None, None, [next_item["guid"]]]

    def test_selection_is_restored_and_singles_are_skipped(self, voice: Bridge):
        single = voice.add_audio_item(_tracks(voice)[0], 20.0, 1.0)
        single["B_UISEL"] = 1
        result = call(voice, item_ops.edit_item, "Voice", takes="crop")
        assert [s["guid"] for s in result["skipped"]] == [single["guid"]]
        selected = [i["guid"] for i in call(voice, item_ops.list_items, "Voice")["items"]
                    if i.get("selected")]
        assert selected == [single["guid"]]

    @pytest.mark.parametrize("kwargs", [
        {"takes": "comp"}, {"takes": "crop", "name": "x"}, {"takes": "crop", "active_take": 0},
        {"active_take": 0, "delete": True}, {"active_take": 0, "split": 1.0},
        {"rename_from": ["a"], "name": "x"}, {"rename_from": ["a", " "]},
    ])
    def test_refusals(self, kwargs):
        with pytest.raises(ValueError):
            item_ops.edit_item(FakeTransport(), "Voice", **kwargs)


class TestRenameFrom:
    def test_time_order_then_track_order(self, voice: Bridge):
        other = voice.add_track("Below")
        voice.add_audio_item(other, 0.0, 1.0)
        call(voice, item_ops.edit_item, ["Below", "Voice"], rename_from=["1", "2", "3"])
        assert names(voice) == [(0.0, "1"), (10.0, "3")]
        assert other["items"][1]["take"]["name"] == "2"

    def test_count_mismatch_changes_nothing(self, voice: Bridge):
        error = call(voice, item_ops.edit_item, "Voice", rename_from=["only"], ok=False)
        assert "1 個" in error and "2 個" in error
        assert names(voice) == [(0.0, "a_01"), (10.0, "b_01")]


class TestRegionsFromFolders:
    @pytest.fixture
    def layers(self, tmp_path) -> Bridge:
        bridge = Bridge(tmp_path)
        bridge.add_track("Hit", depth=1, color=0x1000000 | 255)
        sub = bridge.add_track("Sub", depth=1)
        deep = bridge.add_track("Deep", depth=-1)
        last = bridge.add_track("Last", depth=-1)
        bridge.add_track("Empty", depth=1)
        bridge.add_track("Child", depth=-1)
        loose = bridge.add_track("Loose")
        bridge.add_audio_item(sub, 3.0, 1.0)
        bridge.add_audio_item(deep, 2.0, 1.0)
        bridge.add_audio_item(last, 5.0, 2.0)
        bridge.add_audio_item(loose, 50.0, 1.0)
        return bridge

    def run(self, bridge, track=None, **kwargs):
        return call(bridge, marker_ops.regions_from_folders, track, **kwargs)

    def test_spans_every_descendant(self, layers: Bridge):
        result = self.run(layers)
        (region,) = result["regions"]
        assert (region["name"], region["position"], region["end_position"], region["items"]) == (
            "Hit", 2.0, 7.0, 3)
        assert layers.fake.state.markers[1]["color"] == 0x1000000 | 255
        assert result["skipped"] == [
            {"track": "Empty", "index": 4, "reason": "鳴るアイテムがありません"}]

    def test_calling_again_moves_instead_of_adding(self, layers: Bridge):
        self.run(layers)
        _tracks(layers)[3]["items"][1]["D_LENGTH"] = 4.0
        (region,) = self.run(layers)["regions"]
        assert region["created"] is False and region["end_position"] == 9.0
        assert len(layers.fake.state.markers) == 1

    def test_muted_parts_do_not_count(self, layers: Bridge):
        _tracks(layers)[1]["B_MUTE"] = 1  # Sub とその中の Deep が鳴らない
        assert self.run(layers)["regions"][0]["position"] == 5.0
        _tracks(layers)[0]["B_MUTE"] = 1
        assert self.run(layers)["skipped"][0]["reason"] == "ミュートされています"

    def test_inner_folder_by_name(self, layers: Bridge):
        (region,) = self.run(layers, "Sub")["regions"]
        assert (region["position"], region["end_position"]) == (2.0, 4.0)

    def test_refusals(self, layers: Bridge):
        assert "フォルダの親ではありません" in self.run(layers, "Loose", ok=False)
        _tracks(layers)[4]["name"] = "Hit"
        layers.add_audio_item(_tracks(layers)[5], 1.0, 1.0)
        assert "2 つあります" in self.run(layers, ok=False)
        assert len(layers.fake.state.markers) == 0


class TestRenderName:
    @pytest.mark.parametrize("name, regions, stems, want", [
        (None, True, False, "$region"), (None, False, True, "$track"),
        (None, True, True, "$region-$track"), ("SE_$region_v2", True, False, "SE_$region_v2")])
    def test_patterns(self, name, regions, stems, want):
        assert render_ops._name_pattern(name, regions=regions, stems=stems) == want

    @pytest.mark.parametrize("name, message", [
        ("$date_$region", "ワイルドカード"), ("$track", "ワイルドカード"), ("$regionv2", "ワイルドカード"),
        ("a/$region", "使えない文字"), ("$region.wav", "拡張子"), ("", "指定してください"), ("$", "ワイルドカード")])
    def test_refusals(self, name, message):
        with pytest.raises(ValueError, match=message):
            render_ops._name_pattern(name, regions=True, stems=False)

    def test_single_file_has_no_pattern(self):
        with pytest.raises(ValueError, match="stems / regions"):
            render_ops.render(FakeTransport(), "D:/x.wav", name="a")


class TestLimits:
    def judge(self, limits, *files, wanted=("loudness",)):
        out: dict = {}
        rows = [{"file": f"D:/{i}.wav", **f} for i, f in enumerate(files)]
        render_ops._judge(out, rows, list(wanted), render_ops._parse_limits(limits))
        return out, rows

    def test_only_offenders_warn(self):
        out, rows = self.judge(
            {"true_peak_dbtp": -1, "lufs_i": [-18, -14]},
            {"analysis": {"true_peak_dbtp": -2.0, "lufs_i": -16.0}},
            {"analysis": {"true_peak_dbtp": -0.5, "lufs_i": -20.0}})
        assert [r["within_limits"] for r in rows] == [True, False]
        assert out["limits"] == {"ok": 1, "out_of_range": 1, "not_measured": 0}
        (warning,) = out["warnings"]
        assert "1.wav" in warning and "上限 -1" in warning and "下限 -18" in warning

    def test_unmeasurable_is_not_a_pass(self):
        out, rows = self.judge({"lufs_i": -10}, {"analysis": {"skipped": "無音"}})
        assert rows[0]["within_limits"] is None and "測れませんでした" in out["warnings"][0]

    def test_boundary_is_inside_and_seconds_works(self):
        out, rows = self.judge({"seconds": [None, 2]}, {"seconds": 2.0}, {"seconds": 2.1}, wanted=())
        assert [r["within_limits"] for r in rows] == [True, False]

    def test_default_peak_warning_is_kept(self):
        out, _ = self.judge(None, {"analysis": {"true_peak_dbtp": 0.4}})
        assert "limits" not in out and len(out["warnings"]) == 1

    @pytest.mark.parametrize("limits", [
        {}, {"loud": 1}, {"lufs_i": "x"}, {"lufs_i": [None, None]}, {"lufs_i": [-10, -20]},
        {"lufs_i": True}, {"lufs_i": [1]}, "quiet"])
    def test_bad_limits(self, limits):
        with pytest.raises(ValueError):
            render_ops._parse_limits(limits)


class TestTools:
    """MCP のツールから渡した引数が ops まで届くこと。"""

    @pytest.fixture
    def seen(self, monkeypatch) -> list:
        calls: list = []
        for module, name in ((item_ops, "edit_item"), (marker_ops, "regions_from_folders"),
                             (render_ops, "render")):
            monkeypatch.setattr(module, name,
                                lambda *a, _n=name, **k: calls.append((_n, a[1:], k)) or {})
        return calls

    def invoke(self, name: str, args: dict) -> None:
        import asyncio

        from reaper_mcp.server import build_server

        asyncio.run(build_server(FakeTransport()).call_tool(name, args))

    def test_arguments_arrive(self, seen):
        self.invoke("edit_item", {"track": "V", "active_take": "_02", "rename_from": ["a"]})
        self.invoke("markers", {"action": "regions_from_folders", "track": "Hit"})
        self.invoke("render", {"output": "D:/o", "regions": "all", "name": "SE_$region",
                               "limits": {"lufs_i": [-18, None]}})
        assert (seen[0][2]["active_take"], seen[0][2]["rename_from"]) == ("_02", ["a"])
        assert seen[1][:2] == ("regions_from_folders", ("Hit",))
        assert (seen[2][2]["name"], seen[2][2]["limits"]) == ("SE_$region", {"lufs_i": [-18, None]})

    @pytest.mark.parametrize("args", [
        {"action": "add", "track": "Hit", "name": "x"}, {"action": "regions_from_folders", "at": 1.0}])
    def test_marker_arguments_do_not_mix(self, seen, args):
        with pytest.raises(Exception, match="regions_from_folders"):
            self.invoke("markers", args)
        assert seen == []
