"""place_manifest（効果音のレイヤー構成をまとめて置く）を fake REAPER の上で通す。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reaper_mcp.ops import manifest as manifest_ops

from .fakes import FakeTransport
from .test_bridge_lua import MEDIA_DIR, Bridge, BridgeTransport, _items, _tracks

pytest.importorskip("lupa", reason="lupa（組み込み Lua）が必要")


def _manifest(**over):
    m = {
        "groups": [
            {"name": "01 Whoosh", "color": [70, 120, 220], "tracks": [
                {"name": "Whoosh", "pan": -0.2},
                {"name": "Swish", "volume": -3, "fx": [{"name": "ReaEQ"}]},
            ]},
            {"name": "02 Impact", "tracks": [{"name": "Impact"}]},
        ],
        "items": [
            {"track": "Whoosh", "file": f"{MEDIA_DIR}/kick.wav", "position": 0.5, "length": 0.4,
             "gain_db": -4, "fade_out": 0.05, "name": "H1 whoosh"},
            {"track": "Swish", "file": f"{MEDIA_DIR}/snare.wav", "position": 1.0, "offset": 0.1,
             "pitch": -2, "name": "H2 swish"},
            {"track": "Impact", "file": f"{MEDIA_DIR}/kick.wav", "position": 1.2, "name": "H3 hit"},
        ],
        "markers": [{"t": 0.5, "name": "H1"}, {"t": 1.2, "name": "H3"}],
    }
    m.update(over)
    return m


@pytest.fixture
def studio(tmp_path: Path) -> Bridge:
    bridge = Bridge(tmp_path)
    bridge.add_media(f"{MEDIA_DIR}/kick.wav", length=2.0)
    bridge.add_media(f"{MEDIA_DIR}/snare.wav", length=0.5)
    return bridge


def _names(bridge: Bridge) -> list[str]:
    return [t["name"] for t in _tracks(bridge)]


def _place(bridge: Bridge, m, **kw):
    tr = BridgeTransport(bridge)
    return manifest_ops.place_manifest(tr, m, **kw), tr


class TestPlace:
    def test_one_round_trip_one_undo(self, studio: Bridge):
        result, tr = _place(studio, _manifest())
        assert len(tr.calls) == 1
        assert tr.calls[0]["undo"] == "MCP: place manifest (5 tracks, 3 items)"
        assert result["track_count"] == 5 and result["items"] == 3 and result["markers"] == 2
        assert set(result["tracks"]) == {"01 Whoosh", "Whoosh", "Swish", "02 Impact", "Impact"}

    def test_folders_and_colors(self, studio: Bridge):
        _place(studio, _manifest())
        tracks = _tracks(studio)
        assert _names(studio) == ["01 Whoosh", "Whoosh", "Swish", "02 Impact", "Impact"]
        depth = [t["I_FOLDERDEPTH"] for t in tracks]
        assert depth == [1, 0, -1, 1, -1]
        parent, child = tracks[0]["I_CUSTOMCOLOR"], tracks[1]["I_CUSTOMCOLOR"]
        assert parent & 0x1000000 and child & 0x1000000
        assert parent != child       # 子は明るい色
        assert tracks[1]["D_PAN"] == pytest.approx(-0.2)

    def test_items_get_their_attributes(self, studio: Bridge):
        _place(studio, _manifest())
        whoosh = _items(studio, _tracks(studio)[1])[0]
        assert whoosh["D_POSITION"] == pytest.approx(0.5)
        assert whoosh["D_LENGTH"] == pytest.approx(0.4)
        assert whoosh["D_FADEOUTLEN"] == pytest.approx(0.05)
        swish = _items(studio, _tracks(studio)[2])[0]
        assert swish["D_LENGTH"] == pytest.approx(0.5)      # length を省くとソースの長さ
        assert swish["take"]["D_STARTOFFS"] == pytest.approx(0.1)
        assert swish["take"]["D_PITCH"] == pytest.approx(-2)
        assert swish["take"]["B_PPITCH"] == 0              # 音程を変えるときは保たない

    def test_fx_is_inserted(self, studio: Bridge):
        _place(studio, _manifest())
        n = studio.eval("_R.TrackFX_GetCount(_R.GetTrack(0, 2))")
        assert n == 1

    def test_markers(self, studio: Bridge):
        _place(studio, _manifest())
        assert sorted((m["name"], round(m["pos"], 3)) for m in studio.markers) == [("H1", 0.5), ("H3", 1.2)]

    def test_video_track_shifts_times(self, studio: Bridge):
        video = studio.add_track("SFX_Sample")
        studio.add_media(f"{MEDIA_DIR}/movie.mp4", length=10.0)
        studio.add_audio_item(video, 9.5, 10.0, f"{MEDIA_DIR}/movie.mp4")
        result, _ = _place(studio, _manifest(video_track="SFX_Sample"))
        assert result["origin"] == pytest.approx(9.5)
        whoosh = _items(studio, _tracks(studio)[2])[0]
        assert whoosh["D_POSITION"] == pytest.approx(10.0)
        assert ("H1", 10.0) in [(m["name"], round(m["pos"], 3)) for m in studio.markers]

    def _two_videos(self, studio: Bridge):
        """1 本のトラックに動画を 2 本並べる（a.mp4 は 9.5 秒、b.mp4 は 30 秒）。"""
        video = studio.add_track("Movies")
        studio.add_media(f"{MEDIA_DIR}/a.mp4", length=10.0)
        studio.add_media(f"{MEDIA_DIR}/b.mp4", length=10.0)
        studio.add_audio_item(video, 9.5, 10.0, f"{MEDIA_DIR}/a.mp4")
        return video, studio.add_audio_item(video, 30.0, 10.0, f"{MEDIA_DIR}/b.mp4")

    def test_video_source_picks_that_video(self, studio: Bridge):
        self._two_videos(studio)
        result, _ = _place(studio, _manifest(video_track="Movies", video_source="b.mp4"))
        assert result["origin"] == pytest.approx(30.0)
        assert result["video_item"]["track"] == "Movies"
        assert result["video_item"]["source"] == "b.mp4"
        whoosh = next(t for t in _tracks(studio) if t["name"] == "Whoosh")
        assert _items(studio, whoosh)[0]["D_POSITION"] == pytest.approx(30.5)
        assert ("H1", 30.5) in [(m["name"], round(m["pos"], 3)) for m in studio.markers]

    def test_video_source_ignores_folder_and_case(self, studio: Bridge):
        self._two_videos(studio)
        result, _ = _place(studio, _manifest(video_source="D:\\Clips\\B.MP4"))
        assert result["origin"] == pytest.approx(30.0)        # video_track 無し: 全トラックから探す

    def test_video_source_goes_back_over_trimmed_head(self, studio: Bridge):
        _, b = self._two_videos(studio)
        b["take"]["D_STARTOFFS"] = 2.0                         # 動画の 2 秒目からトリムして置いている
        result, _ = _place(studio, _manifest(video_track="Movies", video_source="b.mp4"))
        assert result["origin"] == pytest.approx(28.0)

    def test_video_source_missing_creates_nothing(self, studio: Bridge):
        self._two_videos(studio)
        with pytest.raises(Exception, match=r"c\.mp4.*a\.mp4, b\.mp4"):
            _place(studio, _manifest(video_track="Movies", video_source="c.mp4"))
        assert _names(studio) == ["Movies"]

    def test_video_source_twice_is_refused(self, studio: Bridge):
        video, _ = self._two_videos(studio)
        studio.add_audio_item(video, 50.0, 10.0, f"{MEDIA_DIR}/b.mp4")
        with pytest.raises(Exception, match="2 個"):
            _place(studio, _manifest(video_track="Movies", video_source="b.mp4"))
        assert _names(studio) == ["Movies"]

    def test_same_marker_names_on_two_videos_both_stay(self, studio: Bridge):
        self._two_videos(studio)
        _place(studio, _manifest(video_track="Movies", video_source="a.mp4"))
        other = _manifest(video_track="Movies", video_source="b.mp4")
        for g in other["groups"]:                               # トラックは動画ごとに名前を変える
            g["name"] = "B " + g["name"]
            for t in g["tracks"]:
                t["name"] = "B " + t["name"]
        for it in other["items"]:
            it["track"] = "B " + it["track"]
        result, _ = _place(studio, other, replace=True)
        assert result["markers"] == 2 and result["removed"] == []
        got = sorted((m["name"], round(m["pos"], 3)) for m in studio.markers)
        assert got == [("H1", 10.0), ("H1", 30.5), ("H3", 10.7), ("H3", 31.2)]

    def test_video_source_must_be_text(self, studio: Bridge):
        with pytest.raises(TypeError, match="video_source"):
            _place(studio, _manifest(video_source=""))

    def test_reference_track(self, studio: Bridge):
        studio.add_media(f"{MEDIA_DIR}/ref.wav", length=3.0)
        _place(studio, _manifest(reference={"file": f"{MEDIA_DIR}/ref.wav", "mute": True}))
        ref = _tracks(studio)[0]
        assert ref["name"] == manifest_ops.REF_TRACK and ref["B_MUTE"] == 1


class TestNothingIsLeftOnFailure:
    def test_missing_file_creates_nothing(self, studio: Bridge):
        m = _manifest()
        m["items"][2]["file"] = f"{MEDIA_DIR}/nope.wav"
        with pytest.raises(Exception, match="nope.wav"):
            _place(studio, m)
        assert _names(studio) == []

    def test_unknown_fx_rolls_back_created_tracks(self, studio: Bridge):
        m = _manifest()
        m["groups"][1]["tracks"][0]["fx"] = [{"name": "NoSuchPlugin XYZ"}]
        with pytest.raises(Exception):
            _place(studio, m)
        assert _names(studio) == []

    def test_existing_name_needs_replace(self, studio: Bridge):
        studio.add_track("Whoosh")
        with pytest.raises(Exception, match="replace"):
            _place(studio, _manifest())
        assert _names(studio) == ["Whoosh"]


class TestReplace:
    def test_replace_swaps_tracks_and_markers(self, studio: Bridge):
        _place(studio, _manifest())
        m = _manifest()
        m["items"][0]["position"] = 0.7
        m["markers"][0]["t"] = 0.7
        result, _ = _place(studio, m, replace=True)
        assert _names(studio) == ["01 Whoosh", "Whoosh", "Swish", "02 Impact", "Impact"]
        assert _items(studio, _tracks(studio)[1])[0]["D_POSITION"] == pytest.approx(0.7)
        assert sorted(m["name"] for m in studio.markers) == ["H1", "H3"]
        assert ("H1", 0.7) in [(m["name"], round(m["pos"], 3)) for m in studio.markers]
        assert "Whoosh" in result["removed"] and "marker H1" in result["removed"]

    def test_other_tracks_are_kept(self, studio: Bridge):
        studio.add_track("Dialogue")
        _place(studio, _manifest())
        _place(studio, _manifest(), replace=True)
        assert _names(studio)[0] == "Dialogue" and len(_names(studio)) == 6


class TestValidation:
    def test_item_on_unknown_track(self):
        m = _manifest()
        m["items"][0]["track"] = "Nope"
        with pytest.raises(ValueError, match="groups にありません"):
            manifest_ops.place_manifest(FakeTransport(), m)

    def test_duplicate_track_names(self):
        m = _manifest()
        m["groups"][1]["tracks"][0]["name"] = "whoosh"
        with pytest.raises(ValueError, match="重複"):
            manifest_ops.place_manifest(FakeTransport(), m)

    def test_unknown_keys_are_reported_not_used(self):
        m = _manifest(normalize={"target": -28})
        m["items"][0]["volume"] = -3
        result = manifest_ops.place_manifest(FakeTransport({"items": 3}), m)
        assert result["ignored"] == ["normalize", "items[].volume"]

    def test_reads_a_file_and_resolves_relative_paths(self, tmp_path: Path):
        m = _manifest()
        m["items"][0]["file"] = "sub/a.wav"
        p = tmp_path / "manifest.json"
        p.write_text(json.dumps(m), encoding="utf-8")
        fake = FakeTransport()
        manifest_ops.place_manifest(fake, str(p))
        assert str((tmp_path / "sub" / "a.wav").resolve()).replace("\\", "\\\\") in fake.last_body
