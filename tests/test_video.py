"""Video Processor（映像用の FX）。"""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("lupa", reason="lupa（組み込み Lua）が必要")

from reaper_mcp.core.videocode import check_code, code_title  # noqa: E402
from reaper_mcp.ops import fx as fx_ops  # noqa: E402
from reaper_mcp.ops import plugin as plugin_ops  # noqa: E402
from reaper_mcp.ops.frame import video_frame  # noqa: E402
from reaper_mcp.ops.video import video_fx  # noqa: E402
from reaper_mcp.server import build_server  # noqa: E402
from reaper_mcp.transport.base import LuaError  # noqa: E402
from tests.fakes import FakeTransport  # noqa: E402
from tests.test_bridge_lua import Bridge, BridgeTransport, _tracks  # noqa: E402

CODE = "// My zoom\n//@param1:zoom 'zoom' 0 -15 15 0\n//@param2:on 'on' 1 0 1 0.5 1\ngfx_blit(0,1);"


@pytest.fixture
def tr(tmp_path) -> BridgeTransport:
    bridge = Bridge(tmp_path)
    track = bridge.add_track("V1")
    bridge.add_audio_item(track, 0.0, 1.0, bridge.add_media("D:/clip.mp4", length=1.0))
    bridge.add_track("V2")
    return BridgeTransport(bridge)


def values(row):
    return {p["name"]: p["value"] for p in row["params"]}


def count(tr, i=0):
    return len(_tracks(tr.bridge)[i]["fx"] or [])


def test_add_with_code_and_params(tr):
    (row,) = video_fx(tr, "add", "V1", code=CODE, params={"zoom": 3.5, "on": False})["fx"]
    assert row["title"] == "My zoom"
    assert (values(row)["zoom"], values(row)["on"]) == ("3.5", "0")
    assert tr.calls[-1]["undo"] == "MCP: add video fx (My zoom)"


def test_new_code_keeps_only_the_knobs_that_were_moved(tr):
    video_fx(tr, "add", "V1", code=CODE, params={"zoom": 3})
    (row,) = video_fx(tr, "set", "V1", code=CODE.replace("'on' 1", "'on' 0"))["fx"]
    assert row["kept"] == ["zoom"]
    assert (values(row)["zoom"], values(row)["on"]) == ("3", "0"), "コードで変えた既定値は効かせる"


def test_a_kept_value_outside_the_new_range_is_dropped(tr):
    video_fx(tr, "add", "V1", code=CODE, params={"zoom": 10})
    (row,) = video_fx(tr, "set", "V1", code=CODE.replace("-15 15", "-5 5"))["fx"]
    assert "kept" not in row and values(row)["zoom"] == "0"


def test_long_code_survives_the_4095_byte_limit(tr):
    code = "// Big\n" + "x=1; // あ\n\n" * 1000 + "gfx_blit(0,1);"
    video_fx(tr, "add", "V1", code=code)
    video_fx(tr, "add", "V1", item=0, code=code + "\n//2")
    assert video_fx(tr, "read", "V1")["fx"][0]["code"] == code
    assert tr.calls[-1]["undo"] is None
    assert video_fx(tr, "read", "V1", item=0)["fx"][0]["code"] == code + "\n//2"


def test_preset_partial_match_and_listing(tr):
    (row,) = video_fx(tr, "add", "V1", preset="反転")["fx"]
    assert row["preset"] == "FX: 色を反転" and row["code"].startswith("// Invert")
    for bad, message in [("クロマ", "複数に当てはまります"), ("?", "FX: 色を反転")]:
        with pytest.raises(LuaError, match=message):
            video_fx(tr, "add", "V1", preset=bad)
    assert count(tr) == 1, "失敗したぶんも、一覧を引くためのぶんも残さない"


def test_which_one(tr):
    video_fx(tr, "add", "V1", code=CODE)
    video_fx(tr, "add", "V1", code="// Title\ngfx_blit(0,1);")
    with pytest.raises(LuaError, match="2 個あります.*My zoom"):
        video_fx(tr, "remove", "V1")
    assert video_fx(tr, "set", "V1", fx="my zoom", params={"zoom": 1})["fx"][0]["index"] == 0
    fx_ops.add_fx(tr, "V1", "ReaEQ")
    with pytest.raises(LuaError, match="Video Processor ではありません"):
        video_fx(tr, "set", "V1", fx=2, params={"zoom": 1})
    assert video_fx(tr, "remove", "V1", fx="Title")["deleted"][0]["code"].startswith("// Title")
    assert video_fx(tr, "read", "V1")["count"] == 1


def test_set_stops_before_touching_anything(tr):
    video_fx(tr, "add", "V1", code=CODE)
    with pytest.raises(LuaError, match="'V2' に Video Processor はありません"):
        video_fx(tr, "set", ["V1", "V2"], params={"zoom": 5})
    assert values(video_fx(tr, "read", "V1")["fx"][0])["zoom"] == "0"


def test_ordinary_fx_tools_work_on_it(tr):
    (row,) = fx_ops.add_fx(tr, "V1", "video processor")["fx"]
    video_fx(tr, "set", "V1", code=CODE)
    (hit,) = fx_ops.set_fx(tr, "V1", row["guid"], params={"zoom": -7.25})["fx"]
    assert hit["params"][0]["value"] == "-7.25"
    with pytest.raises(LuaError, match="範囲は -15 〜 15"):
        fx_ops.set_fx(tr, "V1", row["guid"], params={"zoom": 99})
    assert plugin_ops.find_fx(tr, query="video proc")["fx"][0]["categories"] == ["Video"]


def test_master():
    fake = FakeTransport({"fx": []})
    video_fx(fake, "read", "master")
    assert "GetMasterTrack" in fake.last_body


@pytest.mark.parametrize("kwargs", [
    {"action": "add"}, {"action": "set"}, {"action": "bogus"},
    {"action": "read", "code": "1;"}, {"action": "add", "code": "1;", "preset": "x"},
    {"action": "add", "code": "1;", "fx": 0}, {"action": "set", "code": "1;", "at": 0},
])
def test_bad_combinations_never_reach_reaper(kwargs):
    fake = FakeTransport()
    with pytest.raises(ValueError):
        video_fx(fake, track="V1", **kwargs)
    assert fake.calls == []


@pytest.mark.parametrize("code, message", [
    ("x = (1;\ny=2;", "1 行目の \\( が閉じて"), ("x=1;\ny=2);", "2 行目の \\) に対応"),
    ('a="b;', "閉じていません"), ("/* x", "閉じていません"), ("  ", "空です"),
])
def test_broken_code_is_refused(code, message):
    with pytest.raises(ValueError, match=message):
        check_code(code)


def test_code_warnings():
    assert check_code("function foo(a) ( a ); // bar( {\nfoo(1); x = \"baz( }\"; colorspace='RGBA';") == []
    (brace, unknown) = check_code("x > 1 ? { y = 1; };\ngfx_circle(1,2);")
    assert "1 行目" in brace and "gfx_circle（2 行目）" in unknown
    assert code_title("//@param1:a 'a'") is None


def test_single_quotes_are_not_strings():
    (warning,) = check_code("gfx_setfont(20,'Arial','B');")
    assert "'Arial'" in warning


# -- video_frame ---------------------------------------------------------------

RENDER_KEYS = ("RENDER_FORMAT", "RENDER_FORMAT2", "RENDER_FILE", "RENDER_PATTERN", "RENDER_SETTINGS",
               "RENDER_BOUNDSFLAG", "RENDER_STARTPOS", "RENDER_ENDPOS", "RENDER_TAILFLAG", "RENDER_NORMALIZE")


@pytest.fixture
def frames_dir(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    return tmp_path / "reaper_mcp_frames"


def settings(tr):
    return {k: tr.bridge.fake.state.render[k] or 0 for k in RENDER_KEYS}


def test_frames_come_back_and_nothing_is_left(tr, frames_dir):
    render = tr.bridge.fake.state.render
    render.RENDER_TAILFLAG, render.RENDER_SETTINGS = 3, 3
    tr.bridge.fake.go_background()
    before = settings(tr)
    info, images = video_frame(tr, [0, "bar 2"])
    assert [f["at"] for f in info["frames"]] == ["1.1.0", "2.1.0"] and len(images) == 2
    assert info["size"] == [960, 540] and "warnings" not in info
    assert settings(tr) == before
    assert list(frames_dir.iterdir()) == []
    assert [c["undo"] for c in tr.calls] == [None, None]


def test_frame_starts_half_a_frame_late(tr, frames_dir):
    video_frame(tr, 2.0)
    assert f"start = {2.0 + 0.5 / 30}" in tr.calls[-1]["lua"].replace('["start"]', "start")


def test_settings_come_back_even_if_rendering_fails(tr, frames_dir):
    before = settings(tr)
    tr.bridge.fake.state.on_render = tr.bridge.rt.eval("function() error('boom') end")
    with pytest.raises(LuaError, match="boom"):
        video_frame(tr, 0)
    assert settings(tr) == before


def test_size_follows_the_project(tr, frames_dir):
    tr.bridge.fake.state.projvidw, tr.bridge.fake.state.projvidh = 1080, 1920
    assert video_frame(tr, 0)[0]["size"] == [540, 960]
    assert video_frame(tr, 0, size=[320, 180])[0]["size"] == [320, 180]


@pytest.mark.parametrize("kwargs", [{"at": []}, {"at": [0] * 9}, {"size": [0, 10]}, {"size": 960}])
def test_bad_frame_requests_never_reach_reaper(kwargs):
    fake = FakeTransport()
    with pytest.raises(ValueError):
        video_frame(fake, **kwargs)
    assert fake.calls == []


def test_frame_tool_returns_images(tr, frames_dir):
    result = asyncio.run(build_server(tr).call_tool("video_frame", {"at": 0}))
    assert [c.type for c in result.content] == ["text", "image"]
    assert result.content[1].mime_type == "image/gif"
    names = {t.name for t in asyncio.run(build_server(tr, allow_render=False).list_tools())}
    assert "video_frame" not in names and "video_fx" in names
