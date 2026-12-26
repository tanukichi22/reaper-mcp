"""FX パラメータ・センドのオートメーション。"""

from __future__ import annotations

import pytest

pytest.importorskip("lupa", reason="lupa（組み込み Lua）が必要")

from reaper_mcp.ops import automation as automation_ops  # noqa: E402
from reaper_mcp.ops import fx as fx_ops  # noqa: E402
from reaper_mcp.ops import track as track_ops  # noqa: E402
from tests.fakes import FakeTransport  # noqa: E402
from tests.test_bridge_lua import Bridge, _tracks  # noqa: E402


def call(bridge: Bridge, op, *args, ok: bool = True, **kwargs):
    fake = FakeTransport()
    op(fake, *args, **kwargs)
    obj = bridge.round_trip(fake.last_lua, fake.last_undo)
    assert obj["ok"] is ok, obj.get("error")
    return obj["result"] if ok else obj["error"]


@pytest.fixture
def eq(tmp_path) -> Bridge:
    bridge = Bridge(tmp_path)
    bridge.add_track("Bass")
    bridge.add_track("Reverb Bus")
    call(bridge, fx_ops.add_fx, "Bass", "ReaEQ")
    return bridge


def write(bridge, envelope, points, track="Bass", **kwargs):
    return call(bridge, automation_ops.write_automation, track, points, envelope=envelope, **kwargs)


def envs(bridge, track=0):
    fx = _tracks(bridge)[track]["fx"]
    return [] if fx is None or fx[1]["envs"] is None else list(fx[1]["envs"].values())


class TestFxEnvelope:
    def test_display_values_land_on_the_raw_scale(self, eq: Bridge):
        """ReaEQ の Gain は正規化値と生値がずれる。正規化値を入れると別の値になる。"""
        result = write(eq, {"fx": "ReaEQ", "param": "gain_low_shelf"},
                       [{"at": "bar 2", "value": "-6dB"}, {"at": "bar 3", "value": "3dB"}])
        row = result["tracks"][0]
        assert [float(p["value"].split()[0]) for p in row["points"]] == [-6.0, 3.0]
        assert row["created"] is True and row["active"] is True and row["visible"] is True
        assert row["fx"].endswith("ReaEQ (Cockos)") and row["fx_guid"].startswith("{")

    def test_the_parameter_itself_does_not_move(self, eq: Bridge):
        before = list(_tracks(eq)[0]["fx"][1]["values"].values())
        target = {"fx": 0, "param": "gain_low_shelf"}
        write(eq, target, [{"at": 1.0, "value": "-6dB"}])
        write(eq, {**target, "normalized": True}, [{"at": 1.0, "value": 0.9}])
        assert list(_tracks(eq)[0]["fx"][1]["values"].values()) == pytest.approx(before)

    def test_second_write_reuses_the_envelope(self, eq: Bridge):
        target = {"fx": "ReaEQ", "param": "gain_low_shelf"}
        write(eq, target, [{"at": 1.0, "value": "-6dB"}])
        row = write(eq, target, [{"at": 2.0, "value": "0dB"}], mode="merge")["tracks"][0]
        assert row["created"] is False and row["total_points"] == 3
        assert len(envs(eq)) == 1

    def test_hidden_envelope_is_shown(self, eq: Bridge):
        target = {"fx": "ReaEQ", "param": "gain_low_shelf"}
        write(eq, target, [{"at": 1.0, "value": "-6dB"}])
        envs(eq)[0]["vis"] = 0
        row = write(eq, target, [{"at": 1.0, "value": "-3dB"}])["tracks"][0]
        assert row["shown"] is True and row["visible"] is True

    def test_disabled_eq_band_is_reported(self, eq: Bridge):
        row = write(eq, {"fx": "ReaEQ", "param": "freq_high_pass_5"},
                    [{"at": 1.0, "value": "200Hz"}])["tracks"][0]
        assert row["effective"] is False and "high_pass_5_enabled" in row["note"]

    def test_pseudo_parameter_is_refused(self, eq: Bridge):
        error = call(eq, automation_ops.write_automation, "Bass", [{"at": 1.0, "value": True}],
                     envelope={"fx": "ReaEQ", "param": "high_pass_5_enabled"}, ok=False)
        assert "オートメーションできません" in error

    def test_on_off_values_step_instead_of_sliding(self, eq: Bridge):
        write(eq, {"fx": "ReaEQ", "param": "bypass"}, [{"at": 1.0, "value": True}])
        points = envs(eq)[0]["points"]
        assert points[2]["shape"] == 1 and points[2]["value"] == 1.0

    def test_out_of_range_creates_nothing(self, eq: Bridge):
        error = call(eq, automation_ops.write_automation, "Bass",
                     [{"at": 1.0, "value": "0dB"}, {"at": 2.0, "value": "500dB"}],
                     envelope={"fx": "ReaEQ", "param": "gain_low_shelf"}, ok=False)
        assert "範囲は" in error and envs(eq) == []

    def test_a_later_track_failing_leaves_the_first_untouched(self, eq: Bridge):
        call(eq, automation_ops.write_automation, ["Bass", "Reverb Bus"],
             [{"at": 1.0, "value": "0dB"}],
             envelope={"fx": "ReaEQ", "param": "gain_low_shelf"}, ok=False)
        assert envs(eq) == []


class TestSendEnvelope:
    def test_needs_an_existing_send(self, eq: Bridge):
        error = call(eq, automation_ops.write_automation, "Bass", [{"at": 1.0, "value": "0dB"}],
                     envelope={"send": "Reverb Bus", "param": "volume"}, ok=False)
        assert "route" in error

    @pytest.mark.parametrize("param, value, shown", [
        ("volume", "-6dB", "-6.00dB"), ("pan", "L50", "50%L"), ("mute", True, "ミュート")])
    def test_writes_display_units(self, eq: Bridge, param, value, shown):
        call(eq, track_ops.route, "Bass", "Reverb Bus")
        target = {"send": "Reverb Bus", "param": param}
        row = write(eq, target, [{"at": "bar 2", "value": value}])["tracks"][0]
        assert row["points"][0]["value"] == shown
        assert row["created"] is True and row["active"] is True and row["visible"] is True
        assert row["total_points"] == 2, "ACTIVE を立てたときの初期値 + 書いた 1 点"
        assert write(eq, target, [{"at": "bar 2", "value": value}])["tracks"][0]["created"] is False


@pytest.mark.parametrize("envelope", [
    "width", {}, {"fx": "ReaEQ"}, {"fx": "ReaEQ", "send": "X", "param": "volume"},
    {"send": "X", "param": "width"}, {"fx": "ReaEQ", "param": "wet", "norm": True},
    {"fx": True, "param": "wet"}, {"fx": "ReaEQ", "param": "wet", "normalized": 1},
])
def test_bad_targets_are_refused(envelope):
    with pytest.raises(ValueError):
        automation_ops.write_automation(
            FakeTransport(), "Bass", [{"at": 1.0, "value": 0}], envelope=envelope)
