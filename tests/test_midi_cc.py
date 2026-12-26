"""CC・ピッチベンド・アフタータッチ・プログラムチェンジ。"""

from __future__ import annotations

import pytest

pytest.importorskip("lupa", reason="lupa（組み込み Lua）が必要")

from reaper_mcp.core.units import UnitError, parse_cc_shape, parse_pitchbend  # noqa: E402
from reaper_mcp.ops import midi as midi_ops  # noqa: E402
from tests.fakes import FakeTransport  # noqa: E402
from tests.test_bridge_lua import Bridge  # noqa: E402


@pytest.fixture
def bass(tmp_path) -> Bridge:
    bridge = Bridge(tmp_path)
    bridge.add_track("Bass")
    return bridge


def call(bridge: Bridge, op, *args, ok: bool = True, **kwargs):
    fake = FakeTransport()
    op(fake, *args, **kwargs)
    obj = bridge.round_trip(fake.last_lua, fake.last_undo)
    assert obj["ok"] is ok, obj.get("error")
    return obj["result"] if ok else obj["error"]


def write(bridge, notes, **kwargs):
    return call(bridge, midi_ops.write_midi, "Bass", notes, **kwargs)


def read(bridge, **kwargs):
    return call(bridge, midi_ops.read_midi, "Bass", **kwargs)["items"][0]


def values(item, cc=1):
    return [(e["start"], e["value"]) for e in item.get("cc", [])
            if e.get("cc") == cc and e["chan"] == 1]


NOTE = {"note": "C3", "start": "1.1.0", "len": "1/1"}


class TestWriteAndRead:
    def test_every_kind_round_trips(self, bass: Bridge):
        events = [
            {"cc": 1, "value": 64, "start": "1.1.0", "chan": 1},
            {"pitchbend": -8192, "start": "1.2.0", "chan": 2},
            {"pitchbend": 8191, "start": "1.2.480", "chan": 2},
            {"aftertouch": 100, "start": "1.3.0", "chan": 1, "shape": "slow"},
            {"program": 5, "start": "1.4.0", "chan": 16},
        ]
        result = write(bass, [NOTE, *events])
        assert result["count"] == 1 and result["cc_written"] == 5
        assert result["items"][0]["cc_count"] == 5

        item = read(bass)
        assert item["cc"] == events
        # 読んだものをそのまま書き戻しても変わらない
        write(bass, item["notes"] + item["cc"], item=0)
        again = read(bass)
        assert again["cc"] == events and again["notes"] == item["notes"]

    def test_ramp_is_two_points_and_reaper_interpolates(self, bass: Bridge):
        write(bass, [{"cc": 11, "ramp": [0, 127], "start": "bar 1", "len": "2 bars"}])
        assert read(bass)["cc"] == [
            {"cc": 11, "value": 0, "start": "1.1.0", "chan": 1, "shape": "linear"},
            {"cc": 11, "value": 127, "start": "3.1.0", "chan": 1},
        ]

    def test_joined_ramps_share_the_corner(self, bass: Bridge):
        up = {"cc": 1, "ramp": [0, 100], "start": "bar 1", "len": "1 bars"}
        write(bass, [up, {"cc": 1, "ramp": [100, 0], "start": "bar 2", "len": "1 bars"}])
        rows = read(bass)["cc"]
        assert [(r["value"], r.get("shape")) for r in rows] == [
            (0, "linear"), (100, "linear"), (0, None)]

    def test_a_jump_between_ramps_keeps_both_values(self, bass: Bridge):
        write(bass, [{"cc": 1, "ramp": [0, 100], "start": "bar 1", "len": "1 bars"},
                     {"cc": 1, "ramp": [20, 0], "start": "bar 2", "len": "1 bars"}])
        assert [v for _, v in values(read(bass))] == [0, 100, 20, 0]

    def test_events_do_not_move_the_cursor(self, bass: Bridge):
        write(bass, [{"note": "C3", "len": "1/4"}, {"cc": 64, "value": 127},
                     {"note": "E3", "len": "1/4"}], at="bar 1")
        item = read(bass)
        assert [n["start"] for n in item["notes"]] == ["1.1.0", "1.2.0"]
        assert values(item, 64) == [("1.2.0", 127)]

    def test_a_single_point_makes_a_usable_item(self, bass: Bridge):
        result = write(bass, [{"cc": 1, "value": 64, "start": "bar 2"}])
        assert result["items"][0]["length"] == pytest.approx(0.5)

    def test_no_cc_key_when_there_is_none(self, bass: Bridge):
        result = write(bass, [NOTE])
        assert "cc_count" not in result["items"][0] and "cc_written" not in result
        assert "cc" not in read(bass)

    def test_range_filters(self, bass: Bridge):
        write(bass, [NOTE, {"cc": 1, "value": 1, "start": "1.1.0"},
                     {"cc": 1, "value": 2, "start": "1.3.0"}])
        assert values(read(bass, range=["1.2.0", "bar 2"])) == [("1.3.0", 2)]

    def test_long_recordings_are_cut_and_say_so(self, bass: Bridge, monkeypatch):
        write(bass, [NOTE, *({"cc": 1, "value": i, "start": f"1.1.{i * 10}"} for i in range(9))])
        monkeypatch.setattr(midi_ops, "MAX_CC_ROWS", 4)
        item = read(bass)
        assert len(item["cc"]) == 4 and item["cc_count"] == 9 and item["cc_truncated"] is True


class TestReplaceAndMerge:
    @pytest.fixture
    def filled(self, bass: Bridge) -> Bridge:
        write(bass, [NOTE, {"cc": 1, "value": 10, "start": "1.1.0"},
                     {"cc": 1, "value": 20, "start": "1.3.0"},
                     {"cc": 11, "value": 99, "start": "1.1.0"},
                     {"cc": 1, "value": 77, "start": "1.1.0", "chan": 2}])
        return bass

    def test_rewriting_notes_keeps_the_cc(self, filled: Bridge):
        """録音した CC が、ノートの書き直しで黙って消えない。"""
        result = write(filled, [{"note": "D3", "start": "1.1.0"}], item=0)
        assert result["items"][0]["cc_count"] == 4
        assert [n["note"] for n in read(filled)["notes"]] == ["D3"]

    def test_rewriting_one_cc_keeps_notes_and_other_lanes(self, filled: Bridge):
        write(filled, [{"cc": 1, "value": 5, "start": "1.2.0"}], item=0)
        item = read(filled)
        assert len(item["notes"]) == 1
        assert [(e["cc"], e["value"], e["chan"]) for e in item["cc"]] == [
            (11, 99, 1), (1, 77, 2), (1, 5, 1)]

    def test_merge_replaces_only_the_written_range(self, filled: Bridge):
        """残すと同じ位置に 2 つ並んだり、ランプの途中で古い値へ跳ねたりする。"""
        write(filled, [{"cc": 1, "ramp": [0, 40], "start": "1.2.0", "len": "2 beats"}],
              mode="merge")
        assert [e["value"] for e in read(filled)["cc"] if e["cc"] == 1 and e["chan"] == 1] == [
            10, 0, 40]

    def test_merge_finds_an_item_from_a_point_at_its_start(self, filled: Bridge):
        result = write(filled, [{"cc": 1, "value": 3, "start": "1.1.0"}], mode="merge")
        assert result["items"][0]["created"] is False
        assert values(read(filled))[0] == ("1.1.0", 3)


class TestEditCc:
    @pytest.fixture
    def filled(self, bass: Bridge) -> Bridge:
        write(bass, [NOTE, {"cc": 1, "ramp": [20, 120], "start": "1.1.0", "len": "2 beats"},
                     {"cc": 11, "value": 50, "start": "1.1.0"}])
        return bass

    def edit(self, bridge, select, cc_edit):
        return call(bridge, midi_ops.edit_midi, "Bass", select=select, cc_edit=cc_edit)

    def test_add_clamps_and_reports(self, filled: Bridge):
        result = self.edit(filled, {"cc": 1}, {"add": 10})
        assert result["changed"] == 2 and result["clamped"] == 1
        rows = [e for e in read(filled)["cc"] if e["cc"] == 1]
        assert [e["value"] for e in rows] == [30, 127]
        assert rows[0]["shape"] == "linear", "形は保つ"

    def test_scale_and_set(self, filled: Bridge):
        self.edit(filled, {"cc": 1}, {"scale": 0.5})
        assert [v for _, v in values(read(filled))] == [10, 60]
        self.edit(filled, {"cc": 1, "time_range": ["1.2.0", "bar 2"]}, {"set": 0})
        assert [v for _, v in values(read(filled))] == [10, 0]

    def test_delete_leaves_notes_and_other_cc(self, filled: Bridge):
        assert self.edit(filled, {"cc": 1}, {"delete": True})["changed"] == 2
        item = read(filled)
        assert [e["cc"] for e in item["cc"]] == [11] and len(item["notes"]) == 1

    @pytest.mark.parametrize("kwargs, message", [
        ({"select": {"cc": 1}}, "両方"),
        ({"cc_edit": {"set": 1}}, "両方"),
        ({"select": {"cc": 1}, "cc_edit": {"set": 1}, "transpose": 1}, "同時"),
        ({"select": {"cc": 1}, "cc_edit": {"set": 200}}, "範囲外"),
        ({"select": {"cc": 1}, "cc_edit": {"set": 1, "add": 1}}, "どれか 1 つ"),
        ({"select": {"cc": 1}, "cc_edit": {"delete": False}}, "どれか 1 つ"),
        ({"select": {"cc": 200}, "cc_edit": {"set": 1}}, "0〜127"),
        ({"select": {"cc": 1, "pitch_range": ["C1", "C2"]}, "cc_edit": {"set": 1}}, "pitch_range"),
    ])
    def test_refusals(self, kwargs, message):
        with pytest.raises(ValueError, match=message):
            midi_ops.edit_midi(FakeTransport(), "Bass", **kwargs)


@pytest.mark.parametrize("event, message", [
    ({"cc": 128, "value": 0}, "範囲外"),
    ({"cc": 1, "value": 200}, "範囲外"),
    ({"cc": 1}, "どちらか"),
    ({"cc": 1, "value": 1, "ramp": [0, 1]}, "どちらか"),
    ({"cc": 1, "ramp": [0, 127]}, "len"),
    ({"cc": 1, "value": 1, "len": "1/4"}, "len"),
    ({"cc": 1, "value": 1, "vel": 3}, "vel"),
    ({"cc": 1, "value": 1, "note": "C3"}, "同時"),
    ({"cc": 1, "value": 1, "shape": 1}, "形"),
    ({"cc": 1, "value": 1, "tension": 0.5}, "bezier"),
    ({"program": [1, 2]}, "program"),
    ({"program": 128}, "範囲外"),
    ({"pitchbend": "+5st"}, "bend_range"),
])
def test_bad_events_are_refused_with_their_index(event, message):
    with pytest.raises(ValueError, match=message) as caught:
        midi_ops.write_midi(FakeTransport(), "Bass", [NOTE, event])
    assert "notes[1]" in str(caught.value)


def test_pitchbend_units():
    assert parse_pitchbend("+2st") == 8191 and parse_pitchbend("-2st") == -8192
    assert parse_pitchbend("+1st") == 4096 and parse_pitchbend("+12st", 12) == 8191
    with pytest.raises(UnitError):
        parse_pitchbend(9000)


def test_cc_shapes_are_not_envelope_shapes():
    """CC は 0 = square / 1 = linear。エンベロープと逆（実測）。"""
    assert parse_cc_shape("square") == 0 and parse_cc_shape("linear") == 1
