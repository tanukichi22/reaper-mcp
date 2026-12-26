"""tune: 測りながら 1 つのパラメータを目標値に合わせる。"""

from __future__ import annotations

import asyncio
import math

import pytest

pytest.importorskip("lupa", reason="lupa（組み込み Lua）が必要")

from reaper_mcp.ops import automation as automation_ops  # noqa: E402
from reaper_mcp.ops import fx as fx_ops  # noqa: E402
from reaper_mcp.ops import render as render_ops  # noqa: E402
from reaper_mcp.ops import tune as tune_ops  # noqa: E402
from reaper_mcp.server import build_server  # noqa: E402
from reaper_mcp.transport.base import LuaError  # noqa: E402
from tests.fakes import FakeTransport  # noqa: E402
from tests.test_bridge_lua import MEDIA_DIR, Bridge, BridgeTransport, _tracks  # noqa: E402


# ------------------------------------------------------------------ 探索


def _search(f, goal, *, tol=0.3, lo=0.0, hi=1.0, cur=0.5, limit=30):
    points = {x: f(x) for x in (cur, lo, hi)}
    step = 0
    while min(abs(v - goal) for v in points.values()) > tol:
        x = tune_ops.next_point(points, goal, cur, step)
        assert x is not None and lo < x < hi
        points[x] = f(x)
        step += 1
        assert len(points) <= limit
    return len(points)


def _shelf(x):
    return -20 + 10 * math.log10(0.8 + 0.2 * 10 ** ((-24 + 48 * x) / 10))


def _comp(x):
    t, levels = -60 + 60 * x, [-40 + i * 2 for i in range(18)]
    return 10 * math.log10(sum(10 ** ((v if v < t else t + (v - t) / 4) / 10) for v in levels) / 18)


def _hipass(x):
    cut, freqs = 20 * 1000**x, [60 * (250 / 60) ** (i / 20) for i in range(21)]
    return -18 + 10 * math.log10(sum(1 / (1 + (cut / f) ** 4) for f in freqs) / 21)


@pytest.mark.parametrize("curve", [lambda x: -30 + 24 * x, _shelf, _comp, _hipass])
def test_search_fits_in_the_default_number_of_renders(curve):
    for i in range(40):
        assert _search(curve, curve((i + 0.5) / 40)) <= 8


def test_search_gives_up_when_nothing_brackets_the_goal():
    assert tune_ops.next_point({0.0: -20.0, 1.0: -10.0}, -5.0, 0.5, 0) is None


def test_search_prefers_the_crossing_near_the_current_value():
    points = {0.0: -10.0, 0.4: -20.0, 0.6: -20.0, 1.0: -10.0}
    assert 0.6 < tune_ops.next_point(points, -15.0, 0.9, 0) < 1.0


def test_search_halves_when_one_side_is_silent():
    assert tune_ops.next_point({0.0: tune_ops.SILENT, 1.0: -10.0}, -20.0, 0.5, 0) == 0.5


# ------------------------------------------------------------------ 本体


class Desk:
    """偽 REAPER。書き出した瞬間のフェーダーと FX の値から、測定値を作る。"""

    def __init__(self, bridge: Bridge, monkeypatch):
        self.bridge, self.tr = bridge, BridgeTransport(bridge)
        self.track = bridge.add_track("Bass")
        bridge.add_media(f"{MEDIA_DIR}/bass.wav", length=4.0)
        bridge.add_audio_item(self.track, 0.0, 4.0, f"{MEDIA_DIR}/bass.wav")
        fx_ops.add_fx(self.tr, "Bass", "ReaEQ")
        self.setup = len(bridge.undo_blocks)
        self.tr.calls.clear()
        self.heard: list[float] = []
        self.level = lambda: -20.0 + self.fader() + self.master() + self.gain() / 2
        bridge.fake.state.on_render = lambda: self.heard.append(self.level())
        monkeypatch.setattr(tune_ops, "_measure", self.measure)

    @property
    def undos(self) -> list[str]:
        return list(self.bridge.undo_blocks)[self.setup :]

    def db(self, code: str) -> float:
        return 20 * math.log10(self.bridge.rt.eval(code))

    def fader(self):
        return self.db('reaper.GetMediaTrackInfo_Value(reaper.GetTrack(0, 0), "D_VOL")')

    def master(self):
        return self.db('reaper.GetMediaTrackInfo_Value(reaper.GetMasterTrack(0), "D_VOL")')

    def gain(self):
        shown = self.bridge.rt.eval(
            "select(2, reaper.TrackFX_FormatParamValue(reaper.GetTrack(0, 0), 0, 1,"
            " (reaper.TrackFX_GetParam(reaper.GetTrack(0, 0), 0, 1)), ''))"
        )
        return float(shown.split()[0])

    def measure(self, tr, path, metric):
        value = self.heard[-1]
        value = None if value < -70 else round(value, 1)
        out = dict.fromkeys(tune_ops.LOUDNESS, value)
        out["true_peak_dbtp"] = None if value is None else value + 15
        out[metric] = value if metric != "true_peak_dbtp" else out["true_peak_dbtp"]
        return out

    def tune(self, *args, **kwargs):
        return tune_ops.tune(self.tr, *args, **kwargs)


@pytest.fixture
def desk(tmp_path, monkeypatch) -> Desk:
    monkeypatch.setattr(tune_ops, "missing_dependency", lambda: None)
    return Desk(Bridge(tmp_path), monkeypatch)


GAIN = {"fx": "ReaEQ", "param": "gain_low_shelf"}


def test_fader_reaches_the_target_in_one_undo(desk: Desk):
    r = desk.tune("Bass", "volume", ["-12dB", "12dB"], target={"lufs_i": -16})
    assert r["reached"] and r["changed"]
    assert desk.fader() == pytest.approx(4.0, abs=0.3)
    assert r["measured"]["after"] == pytest.approx(-16, abs=0.3)
    assert r["value"]["before"] == "0.00 dB"
    assert r["renders"] == len(r["tries"]) <= 5
    assert desk.undos == ["MCP: tune Bass volume"]
    assert desk.bridge.open_undo == 0


def test_master_fader(desk: Desk):
    r = desk.tune("MASTER", "volume", ["-12dB", "12dB"], target={"lufs_i": -26})
    assert r["reached"] and r["track"] == "MASTER"
    assert desk.master() == pytest.approx(-6, abs=0.3) and desk.fader() == 0


@pytest.mark.parametrize("measure_at", ["master", "track"])
def test_fx_change_is_relative_to_now(desk: Desk, measure_at):
    r = desk.tune("Bass", between=["-12dB", "0dB"], change={"low": -3}, measure_at=measure_at, **GAIN)
    assert r["reached"], r
    assert r["goal"] == -23.0
    assert desk.gain() == pytest.approx(-6, abs=1.0)
    assert set(r["also"]) == {"lufs_i", "true_peak_dbtp"}


def test_every_try_puts_the_value_back(desk: Desk):
    """試行の合間に落ちても、値は元のまま。"""
    seen = []
    call = desk.tr.call

    def spy(lua, **kw):
        out = call(lua, **kw)
        seen.append((kw.get("undo"), desk.gain()))
        return out

    desk.tr.call = spy
    desk.tune("Bass", between=["-12dB", "0dB"], change={"low": -3}, **GAIN)
    assert {g for undo, g in seen if undo is None} == {0.0}
    assert len([undo for undo, _ in seen if undo]) == 1


def test_a_failed_render_puts_the_value_back(desk: Desk):
    def boom():
        desk.heard.append(desk.level())
        if len(desk.heard) == 2:
            raise RuntimeError("render failed")

    desk.bridge.fake.state.on_render = boom
    before = {k: desk.bridge.render_settings[k] for k in ("RENDER_FILE", "RENDER_PATTERN")}
    with pytest.raises(LuaError):
        desk.tune("Bass", "volume", ["-12dB", "12dB"], target={"lufs_i": -16})
    assert desk.fader() == 0 and desk.undos == []
    assert {k: desk.bridge.render_settings[k] for k in before} == before


def test_already_there_changes_nothing(desk: Desk):
    r = desk.tune("Bass", "volume", ["-6dB", "6dB"], target={"lufs_i": -20.2})
    assert r["reached"] and r["changed"] is False and r["renders"] == 1
    assert desk.undos == []


def _unchanged(desk: Desk, r, reason):
    assert r["reached"] is False and r["reason"] == reason, r
    assert desk.fader() == 0 and desk.gain() == 0 and desk.undos == []


def test_out_of_reach(desk: Desk):
    r = desk.tune("Bass", "volume", ["-3dB", "3dB"], target={"lufs_i": -10})
    _unchanged(desk, r, "out_of_reach")
    assert r["nearest"] == {"value": "3.00 dB", "measured": -17.0}


def test_a_current_value_outside_between_is_not_searched(desk: Desk):
    """今の値（0 dB）が範囲の外なら、範囲と今の値の間を答えにしない。"""
    r = desk.tune("Bass", "volume", ["-12dB", "-6dB"], target={"lufs_i": -23})
    _unchanged(desk, r, "out_of_reach")


def test_no_effect(desk: Desk):
    desk.level = lambda: -20.0
    _unchanged(desk, desk.tune("Bass", "volume", ["-3dB", "3dB"], target={"lufs_i": -10}), "no_effect")


def test_silent(desk: Desk):
    desk.level = lambda: -100.0
    r = desk.tune("Bass", "volume", ["-3dB", "3dB"], target={"lufs_i": -10})
    _unchanged(desk, r, "silent")
    assert r["renders"] == 1


def test_max_renders(desk: Desk):
    desk.level = lambda: -20.0 if desk.fader() < 1.2345 else -10.0
    r = desk.tune("Bass", "volume", ["-3dB", "3dB"], target={"lufs_i": -15}, max_renders=5)
    _unchanged(desk, r, "max_renders")
    assert r["renders"] == 5


def test_steps_too_coarse(desk: Desk):
    desk.bridge.rt.execute("""
      local set = reaper.SetMediaTrackInfo_Value
      function reaper.SetMediaTrackInfo_Value(tr, key, v)
        return set(tr, key, key == "D_VOL" and math.floor(v * 2 + 0.5) / 2 or v)
      end""")
    r = desk.tune("Bass", "volume", ["-6dB", "6dB"], target={"lufs_i": -18}, max_renders=12)
    _unchanged(desk, r, "step_too_coarse")


def test_too_slow(desk: Desk, monkeypatch):
    clock = iter(range(0, 10_000, 20))
    monkeypatch.setattr(tune_ops.time, "monotonic", lambda: next(clock))
    r = desk.tune("Bass", "volume", ["-3dB", "3dB"], target={"lufs_i": -10})
    _unchanged(desk, r, "too_slow")


def test_peak_over_zero_is_warned(desk: Desk):
    r = desk.tune("Bass", "volume", ["0dB", "12dB"], target={"lufs_i": -10})
    assert r["reached"] and "トゥルーピーク" in r["warnings"][0]


def test_automation_is_refused(desk: Desk):
    automation_ops.write_automation(desk.tr, "Bass", [{"at": "bar 1", "value": "0dB"}])
    with pytest.raises(LuaError, match="オートメーション"):
        desk.tune("Bass", "volume", ["-3dB", "3dB"], target={"lufs_i": -10})
    assert desk.heard == []


def test_fx_automation_is_refused(desk: Desk):
    automation_ops.write_automation(desk.tr, "Bass", [{"at": "bar 1", "value": "-3dB"}], envelope=GAIN)
    with pytest.raises(LuaError, match="オートメーション"):
        desk.tune("Bass", between=["-12dB", "0dB"], change={"low": -3}, **GAIN)


def test_bypassed_fx_and_disabled_band_are_refused(desk: Desk):
    with pytest.raises(LuaError, match="Disabled"):
        desk.tune("Bass", "freq_high_pass_5", ["20Hz", "200Hz"], fx="ReaEQ", change={"low": -3})
    fx_ops.set_fx(desk.tr, "Bass", "ReaEQ", enabled=False)
    with pytest.raises(LuaError, match="バイパス"):
        desk.tune("Bass", between=["-12dB", "0dB"], change={"low": -3}, **GAIN)


def test_playing_is_refused(desk: Desk):
    desk.bridge.fake.state.play_state = 1
    with pytest.raises(LuaError, match="再生"):
        desk.tune("Bass", "volume", ["-3dB", "3dB"], target={"lufs_i": -10})


def test_touching_the_value_midway_stops(desk: Desk):
    """利用者が途中で動かした値は、上書きも「元に戻す」もしない。"""
    def touch():
        desk.heard.append(desk.level())
        if len(desk.heard) == 1:
            _tracks(desk.bridge)[0]["D_VOL"] = 0.5

    desk.bridge.fake.state.on_render = touch
    with pytest.raises(LuaError, match="途中で値が変わりました"):
        desk.tune("Bass", "volume", ["-12dB", "12dB"], target={"lufs_i": -10})
    assert _tracks(desk.bridge)[0]["D_VOL"] == 0.5


def test_track_names_that_cannot_be_files_still_work(desk: Desk):
    _tracks(desk.bridge)[0]["name"] = "Bass/DI"
    r = desk.tune("Bass/DI", "volume", ["-12dB", "12dB"], change={"lufs_i": -3}, measure_at="track")
    assert r["reached"]


@pytest.mark.parametrize("args, kwargs, message", [
    ((["Bass"], "volume", [-3, 3]), {"target": {"lufs_i": -10}}, "1 本"),
    (("Bass", "pan", [-3, 3]), {"target": {"lufs_i": -10}}, "volume"),
    (("Bass", "volume", [-3]), {"target": {"lufs_i": -10}}, "between"),
    (("Bass", "volume", [3, 3]), {"target": {"lufs_i": -10}}, "同じ"),
    (("Bass", "volume", [-3, 3]), {}, "どちらか"),
    (("Bass", "volume", [-3, 3]), {"target": {"lufs_i": -10}, "change": {"low": 1}}, "どちらか"),
    (("Bass", "volume", [-3, 3]), {"target": {"lufs_i": -10, "low": 1}}, "1 項目"),
    (("Bass", "volume", [-3, 3]), {"target": {"loud": -10}}, "知らない"),
    (("Bass", "volume", [-3, 3]), {"target": {"lufs_i": "-10"}}, "数値"),
    (("Bass", "volume", [-3, 3]), {"target": {"lufs_i": -10}, "max_renders": 2}, "max_renders"),
    (("Bass", "volume", [-3, 3]), {"target": {"lufs_i": -10}, "tolerance": 0}, "tolerance"),
    (("Bass", "volume", [-3, 3]), {"target": {"lufs_i": -10}, "measure_at": "x"}, "measure_at"),
    (("Bass", "x", [False, True]), {"fx": "ReaEQ", "target": {"lufs_i": -10}}, "on/off"),
])
def test_bad_arguments_stop_before_reaper(args, kwargs, message):
    tr = FakeTransport()
    with pytest.raises(ValueError, match=message):
        tune_ops.tune(tr, *args, **kwargs)
    assert not tr.calls


def test_bands_need_the_analysis_extra(monkeypatch):
    monkeypatch.setattr(tune_ops, "missing_dependency", lambda: "pip install X")
    with pytest.raises(ValueError, match="pip install X"):
        tune_ops.tune(FakeTransport(), "Bass", "volume", [-3, 3], change={"low": -3})


def test_measures_the_band_as_an_absolute_level(monkeypatch, tmp_path):
    np = pytest.importorskip("numpy")
    sf = pytest.importorskip("soundfile")
    monkeypatch.setattr(render_ops, "_measure_file", lambda *a: {"lufs_i": -20.0})
    t = np.arange(44100 * 2) / 44100
    got = []
    for i, gain in enumerate((0.5, 0.25)):
        path = tmp_path / f"{i}.wav"
        sf.write(path, gain * np.sin(2 * np.pi * 100 * t), 44100)
        got.append(tune_ops._measure(None, str(path), "low")["low"])
    assert got[0] - got[1] == pytest.approx(6.02, abs=0.1)


def test_tool_is_hidden_without_render_or_writes():
    def names(**kw):
        return {t.name for t in asyncio.run(build_server(FakeTransport(), **kw).list_tools())}

    assert "tune" in names(profile="mix")
    assert "tune" not in names(allow_render=False) and "tune" not in names(read_only=True)
