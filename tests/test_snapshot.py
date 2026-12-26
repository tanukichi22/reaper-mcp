"""スナップショットのうち、REAPER 無しで確かめられるもの。

実機での一連の流れ（保存 → 変更 → 比較 → 一部復元 → 全部復元 → undo）は手元の検証で確かめる。
"""

from __future__ import annotations

import copy
import re
from typing import Any

import pytest

from reaper_mcp.core import rppchunk as rpp
from reaper_mcp.ops import snapshot as snap_ops
from reaper_mcp.transport.base import Transport

# 実機（REAPER 7.80）の GetTrackStateChunk の形をなぞったもの
BASS = """<TRACK
NAME Bass
PEAKCOL 16576
AUTOMODE 0
PANLAWFLAGS 3
VOLPAN 1 0 -1 -1 1
MUTESOLO 0 0 0
IPHASE 0
ISBUS 0 0
NCHAN 4
FX 1
TRACKID {0B2620D6-4158-494C-B8CA-37F9843F4A6B}
PERF 0
AUXRECV 0 3 1 0 0 0 0 0 2 -1:U 0 -1 ''
<AUXVOLENV
EGUID {11111111-1111-1111-1111-111111111111}
ACT 1 -1
PT 0 1 0
>
MIDIOUT -1 -1
MAINSEND 1 0
<VOLENV2
EGUID {22222222-2222-2222-2222-222222222222}
ACT 1 -1
PT 0 1 0
>
<FXCHAIN
SHOW 0
LASTSEL 0
DOCKED 0
BYPASS 0 0 0
<VST "VST: ReaComp (Cockos)" reacomp.dll 0 "" 1919247213<5653547265636D726561636F6D700000> ""
bWNlcu5e7f4CAAAAAQAAAAAAAAACAAAAAAAAAAIAAAABAAAAAAAAAAIAAAAAAAAAWAAAAAEAAAAAABAA
AAAQAAAA
>
FLOATPOS 0 0 0 0
FXID {B6D2BDD6-2ED8-469C-B9F4-8FC903895194}
WAK 0 0
>
<ITEM
POSITION 0
LENGTH 2
IGUID {EA94432C-E608-4E56-AE06-88B843DB2759}
IID 47306
NAME ""
GUID {A1223637-325D-449F-BE33-5F6D4BEF0D74}
<SOURCE MIDI
HASDATA 1 960 QN
POOLEDEVTS {6879A759-5CB1-4CB6-8428-DAAF3A94FF0D}
E 0 90 3c 5f
E 960 80 3c 00
GUID {3801DEC7-9A56-4D91-AEFC-77074599158A}
>
>
>
"""

PLAIN = """<TRACK
NAME Pad
VOLPAN 0.5 0 -1 -1 1
MUTESOLO 1 0 0
IPHASE 0
TRACKID {AAAAAAAA-0000-0000-0000-000000000000}
MIDIOUT -1 -1
MAINSEND 0 0
>
"""


def _children_keys(chunk: rpp.Chunk) -> list[str]:
    return [
        ("<" + c.tag) if isinstance(c, rpp.Block) else rpp.key_of(c) for c in chunk.root.children
    ]


# ----------------------------------------------------------------- 木


class TestParse:
    @pytest.mark.parametrize("text", [BASS, PLAIN, BASS.rstrip("\n"), "  " + BASS.replace("\n", "\n  ")])
    def test_round_trip_is_byte_identical(self, text):
        assert rpp.serialize(rpp.parse(text)) == text

    def test_crlf_survives(self):
        text = BASS.replace("\n", "\r\n")
        assert rpp.serialize(rpp.parse(text)) == text

    def test_structure(self):
        c = rpp.parse(BASS)
        assert c.root.tag == "TRACK"
        assert [b.tag for b in rpp.item_blocks(c)] == ["ITEM"]
        assert [b.tag for b in rpp.fx_plugin_blocks(c)] == ["VST"]
        assert [b.tag for b in rpp.automation_blocks(c)] == ["VOLENV2"], "AUX のエンベロープはセンド側"
        assert rpp.item_guid(rpp.item_blocks(c)[0]) == "{EA94432C-E608-4E56-AE06-88B843DB2759}"

    @pytest.mark.parametrize("text", ["<TRACK\nNAME x\n", "NAME x\n<TRACK\n>\n", "<TRACK\n>\n>\n", ""])
    def test_broken_chunks_are_refused(self, text):
        with pytest.raises(rpp.ChunkError):
            rpp.parse(text)


class TestReplacePart:
    def test_fx_replaces_only_the_chain(self):
        cur, snap = rpp.parse(BASS), rpp.parse(BASS.replace("1919247213", "999").replace("FX 1", "FX 0"))
        out = rpp.replace_part(rpp.replace_part(cur, snap, "fx"), snap, "fx_enabled")
        text = rpp.serialize(out)
        assert "999" in text and "FX 0" in text
        assert _children_keys(out) == _children_keys(cur), "並びが変わった"
        assert text.count("<ITEM") == 1

    def test_fx_is_removed_when_the_snapshot_has_none(self):
        out = rpp.replace_part(rpp.parse(BASS), rpp.parse(PLAIN), "fx")
        keys = _children_keys(out)
        assert "<FXCHAIN" not in keys
        assert "<ITEM" in keys

    def test_fx_is_inserted_before_items_when_the_current_has_none(self):
        no_fx = rpp.serialize(rpp.replace_part(rpp.parse(BASS), rpp.parse(PLAIN), "fx"))
        out = rpp.replace_part(rpp.parse(no_fx), rpp.parse(BASS), "fx")
        keys = _children_keys(out)
        assert keys.index("<FXCHAIN") < keys.index("<ITEM")

    def test_mix_lines(self):
        out = rpp.serialize(rpp.replace_part(rpp.parse(BASS), rpp.parse(PLAIN), "mix"))
        assert "VOLPAN 0.5 0 -1 -1 1" in out and "MUTESOLO 1 0 0" in out
        assert "PANLAWFLAGS" not in out, "スナップショットに無い mix の行は消える"
        assert "<FXCHAIN" in out and "NAME Bass" in out

    def test_sends_keep_their_envelopes_and_land_before_midiout(self):
        out = rpp.replace_part(rpp.parse(PLAIN), rpp.parse(BASS), "sends")
        keys = _children_keys(out)
        assert keys.index("AUXRECV") < keys.index("<AUXVOLENV") < keys.index("MIDIOUT")
        assert "MAINSEND 0 0" in rpp.serialize(out), "MAINSEND は別の部分"

    def test_mainsend_is_its_own_part(self):
        out = rpp.serialize(rpp.replace_part(rpp.parse(BASS), rpp.parse(PLAIN), "mainsend"))
        assert "MAINSEND 0 0" in out and "AUXRECV" in out

    def test_items_and_automation(self):
        out = rpp.replace_part(rpp.parse(BASS), rpp.parse(PLAIN), "items")
        assert "<ITEM" not in _children_keys(out)
        out = rpp.replace_part(rpp.parse(BASS), rpp.parse(PLAIN), "automation")
        keys = _children_keys(out)
        assert "<VOLENV2" not in keys and "<AUXVOLENV" in keys


class TestGuidsAndSends:
    def test_regenerate_item_guids_keeps_the_pool(self):
        block = rpp.item_blocks(rpp.parse(BASS))[0]
        new = rpp.node_text(rpp.regenerate_item_guids(block))
        old = rpp.node_text(block)
        assert "EA94432C" not in new and "A1223637" not in new and "3801DEC7" not in new
        assert "POOLEDEVTS {6879A759-5CB1-4CB6-8428-DAAF3A94FF0D}" in new
        assert len(new.splitlines()) == len(old.splitlines())
        assert re.search(r"IGUID \{[0-9A-F-]{36}\}", new)

    def test_auxrecv_becomes_a_guid_placeholder(self):
        order = ["{KICK}", "{BASS}"]
        out, dropped = rpp.placeholder_auxrecv(rpp.parse(BASS), order, lambda g: True)
        text = rpp.serialize(out)
        assert "AUXRECV @{KICK}@ 3 1 0" in text
        assert dropped == []

    def test_auxrecv_from_a_vanished_track_is_dropped_with_its_envelope(self):
        out, dropped = rpp.placeholder_auxrecv(rpp.parse(BASS), ["{KICK}"], lambda g: g != "{KICK}")
        keys = _children_keys(out)
        assert "AUXRECV" not in keys and "<AUXVOLENV" not in keys
        assert "MIDIOUT" in keys
        assert dropped == [0]

    def test_comparable_text_ignores_what_reaper_rewrites(self):
        """実機: SetTrackStateChunk の後に LANEREC が増え、プラグインの最終行が変わる。"""
        after = BASS.replace("MAINSEND 1 0", "MAINSEND 1 0\nLANEREC -1 -1 -1 0").replace(
            "\nAAAQAAAA\n", "\nAFByb2dyYW0gMQAQAAAA\n"
        )
        assert rpp.comparable_text(rpp.parse(after)) == rpp.comparable_text(rpp.parse(BASS))
        changed = BASS.replace("bWNlcu5e7f4C", "XXXXXXXXXXXX")
        assert rpp.comparable_text(rpp.parse(changed)) != rpp.comparable_text(rpp.parse(BASS))

    def test_comparable_text_can_skip_a_plugin_body(self):
        """Kontakt は読むたびに中身が変わる。番号で指定したものだけ中身を見ない。"""
        changed = BASS.replace("bWNlcu5e7f4C", "XXXXXXXXXXXX")
        assert rpp.comparable_text(rpp.parse(changed), [0]) == rpp.comparable_text(
            rpp.parse(BASS), [0]
        )
        # どのプラグインかは比べる
        other = BASS.replace("VST: ReaComp", "VST: ReaEQ")
        assert rpp.comparable_text(rpp.parse(other), [0]) != rpp.comparable_text(
            rpp.parse(BASS), [0]
        )
        # 範囲の外の番号は無視
        assert rpp.comparable_text(rpp.parse(BASS), [5]) == rpp.comparable_text(rpp.parse(BASS))


# ----------------------------------------------------------------- 差分


def _track(guid: str, name: str, index: int, **kw: Any) -> dict[str, Any]:
    row = {"guid": guid, "name": name, "index": index, "master": False, "volume_db": 0.0,
           "pan": 0.0, "mute": False, "solo": False, "folder_depth": 0, "fx": [], "sends": [],
           "items": [], "envelopes": {}, "chunk": PLAIN}
    row.update(kw)
    return row


def _state(*tracks: dict[str, Any], tempo: Any = None, markers: Any = None) -> dict[str, Any]:
    master = _track("MASTER", "MASTER", -1, master=True)
    return {"tracks": [*tracks, master],
            "tempo": tempo or {"markers": [], "base": {"bpm": 120, "num": 4, "den": 4}},
            "markers": markers or []}


class TestDiff:
    def test_same_state_has_no_changes(self):
        a = _state(_track("{A}", "Kick", 0))
        d = snap_ops.diff_states(a, copy.deepcopy(a))
        assert d["changes"] == [] and d["tempo"] is None and d["markers"] is None
        assert d["tracks"] == {"added": [], "removed": [], "renamed": [], "reordered": False}

    def test_volume_is_rounded_to_a_tenth(self):
        a = _state(_track("{A}", "Kick", 0, volume_db=-6.02))
        b = _state(_track("{A}", "Kick", 0, volume_db=-5.98))
        assert snap_ops.diff_states(a, b)["changes"] == []
        b = _state(_track("{A}", "Kick", 0, volume_db=-3.0))
        assert snap_ops.diff_states(a, b)["changes"][0]["volume_db"] == [-6.0, -3.0]

    def test_tracks_are_matched_by_guid(self):
        a = _state(_track("{A}", "Gtr", 0), _track("{B}", "Bass", 1))
        b = _state(_track("{B}", "Bass", 0), _track("{A}", "Gtr L", 1), _track("{C}", "Pad", 2))
        t = snap_ops.diff_states(a, b)["tracks"]
        assert t["renamed"] == [{"from": "Gtr", "to": "Gtr L"}]
        assert t["added"] == ["Pad"] and t["reordered"] is True

    def test_fx_params_bypass_and_state_only(self):
        fx_a = [{"guid": "{F1}", "name": "ReaEQ", "bypass": False, "params": {"Freq": "80.0"},
                 "state_hash": "aa"},
                {"guid": "{F2}", "name": "Kontakt", "bypass": False, "params": {"Vol": "0.0"},
                 "state_hash": "bb"}]
        fx_b = copy.deepcopy(fx_a)
        fx_b[0]["params"]["Freq"] = "120.0"
        fx_b[0]["bypass"] = True
        fx_b[1]["state_hash"] = "cc"
        fx_b.append({"guid": "{F3}", "name": "ReaComp", "params": {}})
        d = snap_ops.diff_states(_state(_track("{A}", "Bass", 0, fx=fx_a)),
                                 _state(_track("{A}", "Bass", 0, fx=fx_b)))
        fx = d["changes"][0]["fx"]
        assert fx["added"] == ["ReaComp"]
        assert fx["params"] == [{"fx": "ReaEQ", "param": "Freq", "from": "80.0", "to": "120.0"}]
        assert fx["bypass"][0]["bypass"] == [False, True]
        assert fx["state_only"] == ["Kontakt"]

    def test_volatile_plugin_is_unchecked_not_changed(self):
        """読むたびに中身が変わるプラグインは state_only にせず、差の外の unchecked_fx に出す。"""
        fx = [{"guid": "{F2}", "name": "Kontakt", "params": {"Vol": "0.0"},
               "state_volatile": True}]
        a = _state(_track("{A}", "Keys", 0, fx=fx))
        d = snap_ops.diff_states(a, copy.deepcopy(a))
        assert d["changes"] == []
        assert d["unchecked_fx"] == [{"track": "Keys", "fx": "Kontakt"}]
        # 表示値が変わっていれば普通の差
        b = copy.deepcopy(a)
        b["tracks"][0]["fx"][0]["params"]["Vol"] = "-6.0"
        d = snap_ops.diff_states(a, b)
        assert d["changes"][0]["fx"]["params"][0]["to"] == "-6.0"
        assert "unchecked_fx" not in d

    def test_volatile_plugin_gets_no_state_hash(self):
        t = _track("{A}", "Bass", 0, chunk=BASS,
                   fx=[{"name": "ReaComp", "params": {}, "state_volatile": True}])
        snap_ops._add_hashes(t)
        assert "state_hash" not in t["fx"][0]

    def test_items_moved_and_midi(self):
        item = {"guid": "{I}", "name": "bass", "position": 0.0, "position_mbt": "1.1.0",
                "length": 2.0, "midi_hash": "x"}
        moved = dict(item, position=2.0, position_mbt="2.1.0", midi_hash="y")
        d = snap_ops.diff_states(_state(_track("{A}", "Bass", 0, items=[item])),
                                 _state(_track("{A}", "Bass", 0, items=[moved])))
        items = d["changes"][0]["items"]
        assert items["moved"][0]["position"] == ["1.1.0", "2.1.0"]
        assert items["midi_changed"] == ["bass"]

    def test_big_diffs_are_truncated(self):
        pa = {f"P{i}": "0" for i in range(80)}
        pb = {f"P{i}": "1" for i in range(80)}
        d = snap_ops.diff_states(
            _state(_track("{A}", "X", 0, fx=[{"guid": "{F}", "name": "Big", "params": pa}])),
            _state(_track("{A}", "X", 0, fx=[{"guid": "{F}", "name": "Big", "params": pb}])),
        )
        assert len(d["changes"][0]["fx"]["params"]) == snap_ops.DIFF_LIMIT
        assert d["truncated"] == {"fx.params": 30}

    def test_tempo_and_markers(self):
        a = _state(_track("{A}", "X", 0), markers=[
            {"region": False, "number": 1, "name": "Verse", "position": 2.0},
        ])
        b = _state(_track("{A}", "X", 0),
                   tempo={"markers": [{"time": 0, "bpm": 100, "num": 4, "den": 4}],
                          "base": {"bpm": 100, "num": 4, "den": 4}},
                   markers=[{"region": False, "number": 1, "name": "Verse", "position": 2.4},
                            {"region": True, "number": 1, "name": "Intro", "position": 0,
                             "end_position": 2}])
        d = snap_ops.diff_states(a, b)
        assert d["tempo"]["to"]["base"]["bpm"] == 100
        assert d["markers"]["added"] == [{"number": 1, "name": "Intro", "region": True}]
        assert d["markers"]["changed"][0]["position"] == [2.0, 2.4]

    def test_only_some_tracks(self):
        a = _state(_track("{A}", "Kick", 0, volume_db=-6.0), _track("{B}", "Bass", 1))
        b = _state(_track("{A}", "Kick", 0, volume_db=0.0), _track("{B}", "Bass", 1, mute=True))
        d = snap_ops.diff_states(a, b, only={"{B}"})
        assert [c["track"] for c in d["changes"]] == ["Bass"]
        assert d["tempo"] is None and d["markers"] is None

    def test_measure_mismatch(self):
        a = {"range": None, "tracks": None, "master": {"loudness": {"lufs_i": -14.0}}}
        b = {"range": ["bar 1", "bar 2"], "tracks": None, "master": {"loudness": {"lufs_i": -12.0}}}
        assert "measure_mismatch" in snap_ops._measure_diff(a, b)
        b["range"] = None
        assert snap_ops._measure_diff(a, b)["master"]["lufs_i"] == 2.0


class TestOrder:
    def test_partial_restore_keeps_the_current_order(self):
        out = snap_ops._final_order(["{B}", "{A}"], ["{A}", "{B}", "{C}"], ["{C}"], set(), False)
        assert out == ["{B}", "{A}", "{C}"]

    def test_full_restore_uses_the_saved_order_and_anchors_extras(self):
        out = snap_ops._final_order(
            ["{B}", "{X}", "{A}"], ["{A}", "{B}", "{C}"], ["{C}"], set(), True
        )
        assert out == ["{A}", "{B}", "{X}", "{C}"]

    def test_removed_extras_disappear(self):
        out = snap_ops._final_order(["{A}", "{X}"], ["{A}"], [], {"{X}"}, True)
        assert out == ["{A}"]


class TestResolveTracks:
    def test_names_guids_and_master(self):
        st = _state(_track("{A}", "Kick", 0), _track("{B}", "Bass DI", 1))
        assert snap_ops._resolve_tracks(["kick", "{B}", "master"], [st]) == {"{A}", "{B}", "MASTER"}
        assert snap_ops._resolve_tracks("DI", [st]) == {"{B}"}
        with pytest.raises(ValueError, match="ありません"):
            snap_ops._resolve_tracks("Vox", [st])

    def test_ambiguous_names(self):
        st = _state(_track("{A}", "Gtr L", 0), _track("{B}", "Gtr R", 1))
        with pytest.raises(ValueError, match="複数に一致"):
            snap_ops._resolve_tracks("gtr", [st])


# ----------------------------------------------------------------- ファイル


class TestStore:
    def test_store_dir(self, tmp_path):
        d, warn = snap_ops._store_dir({"file": str(tmp_path / "song.rpp"), "resource": "x"})
        assert d == tmp_path / ".reaper-mcp" / "snapshots" / "song" and warn is None
        d, warn = snap_ops._store_dir({"file": "", "resource": str(tmp_path)})
        assert d == tmp_path / "reaper-mcp" / "snapshots" / "_unsaved" and warn

    def test_write_read_and_auto_pruning(self, tmp_path):
        st = _state(_track("{A}", "Kick", 0))
        named = snap_ops._store(tmp_path, st, name="keep", note=None, auto=False)
        ids = [snap_ops._store(tmp_path, st, name=None, note="a", auto=True, sid=f"s-auto-{i:02d}")
               ["meta"]["id"] for i in range(snap_ops.AUTO_KEEP + 3)]
        rows = snap_ops._read_index(tmp_path)
        autos = [r for r in rows if r["auto"]]
        assert len(autos) == snap_ops.AUTO_KEEP
        assert ids[0] not in {r["id"] for r in rows}, "古い自動のものが残っている"
        assert any(r["id"] == named["meta"]["id"] for r in rows), "名前付きは消さない"
        assert not (tmp_path / f"{ids[0]}.json.gz").exists()
        doc = snap_ops._read_doc(tmp_path, named["meta"]["id"])
        assert doc["tracks"][0]["name"] == "Kick"

    def test_find_by_id_or_name(self, tmp_path):
        rows = [{"id": "s-1", "name": "before-eq"}, {"id": "s-2", "name": None}]
        assert snap_ops._find(rows, "BEFORE-EQ", "a")["id"] == "s-1"
        assert snap_ops._find(rows, "s-2", "a")["id"] == "s-2"
        with pytest.raises(ValueError, match="before-eq"):
            snap_ops._find(rows, "nope", "a")


# ----------------------------------------------------------------- 復元の計画


class _Recorder(Transport):
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def call(self, lua: str, *, undo: str | None = None, timeout: float | None = None) -> Any:
        self.calls.append({"lua": lua, "undo": undo})
        return {"set": 0, "track_count": 0}

    def is_alive(self) -> bool:
        return True


KICK_CHUNK = PLAIN.replace("NAME Pad", "NAME Kick").replace("AAAAAAAA", "KKKKKKKK")


class TestRestorePlan:
    @pytest.fixture
    def saved(self, tmp_path, monkeypatch):
        """Kick → Bass のセンドがある状態を保存し、今は Kick が消えて Bass の音量が違う。"""
        project = {"file": str(tmp_path / "song.rpp"), "resource": str(tmp_path)}
        snap = _state(
            _track("{K}", "Kick", 0, chunk=KICK_CHUNK),
            _track("{B}", "Bass", 1, chunk=BASS),
        )
        snap["project"] = project
        store, _ = snap_ops._store_dir(project)
        snap_ops._store(store, snap, name="A", note=None, auto=False)

        now_bass = BASS.replace("AUXRECV 0 3", "AUXRECV 0 3").replace("VOLPAN 1 0", "VOLPAN 0.25 0")
        current = _state(_track("{B}", "Bass", 0, chunk=now_bass))
        current["project"] = project
        monkeypatch.setattr(snap_ops, "_capture", lambda tr, budget=0: copy.deepcopy(current))
        return store

    def test_full_restore_recreates_and_remaps_sends(self, saved):
        tr = _Recorder()
        out = snap_ops.restore_snapshot(tr, "A")
        assert out["recreated"] == ["Kick"]
        assert out["undo"] == "MCP: restore A"
        assert tr.calls[-1]["undo"] == "MCP: restore A"
        lua = tr.calls[-1]["lua"]
        assert "@{K}@" in lua, "送り元の番号を GUID の印にしていない"
        assert re.search(r"create\s*=\s*\{\s*\"\{K\}\"", lua)
        assert out["auto_snapshot"]
        rows = snap_ops._read_index(saved)
        assert any(r["auto"] and r["note"] == "before-restore A" for r in rows)

    def test_partial_mix_restore_only_touches_mix(self, saved):
        tr = _Recorder()
        out = snap_ops.restore_snapshot(tr, "A", tracks=["Bass"], parts=["mix"])
        assert out["restored"] == [{"track": "Bass", "parts": ["mix"]}]
        assert out["recreated"] == []
        lua = tr.calls[-1]["lua"]
        assert "VOLPAN 1 0 -1 -1 1" in lua

    def test_sends_from_a_track_that_stays_gone_are_dropped(self, saved):
        tr = _Recorder()
        out = snap_ops.restore_snapshot(tr, "A", tracks=["Bass"], parts=["sends"])
        assert out["dropped_sends"] == [{"track": "Bass", "from_index": 0}]
        assert "AUXRECV" not in tr.calls[-1]["lua"].split("local plan", 1)[1].split("local created")[0]

    def test_dry_run_changes_nothing(self, saved):
        tr = _Recorder()
        out = snap_ops.restore_snapshot(tr, "A", dry_run=True)
        assert out["dry_run"] is True and tr.calls == []
        assert out["tracks"]["added"] == ["Kick"]

    def test_dry_run_shows_only_what_the_parts_restore(self, saved, monkeypatch):
        """parts=["fx"] の dry_run に音量や改名の差が出ていた。"""
        current = _state(
            _track("{B}", "Bass 2", 0, chunk=BASS, volume_db=-3.0,
                   fx=[{"name": "ReaEQ", "bypass": False, "offline": False, "params": {}}]),
        )
        current["project"] = {"file": str(saved.parent.parent.parent / "song.rpp"), "resource": ""}
        monkeypatch.setattr(snap_ops, "_capture", lambda tr, budget=0: copy.deepcopy(current))
        tr = _Recorder()
        out = snap_ops.restore_snapshot(tr, "A", tracks=["Bass"], parts=["fx"], dry_run=True)
        assert tr.calls == []
        assert [set(c) - {"track", "guid"} for c in out["changes"]] == [{"fx"}]
        assert out["tracks"]["renamed"] == [] and out["tracks"]["reordered"] is False

        mix = snap_ops.restore_snapshot(tr, "A", tracks=["Bass"], parts=["mix"], dry_run=True)
        assert [set(c) - {"track", "guid"} for c in mix["changes"]] == [{"volume_db"}]

        whole = snap_ops.restore_snapshot(tr, "A", tracks=["Bass"], dry_run=True)
        assert {"fx", "volume_db"} <= set(whole["changes"][0])
        assert whole["tracks"]["renamed"] == [{"from": "Bass 2", "to": "Bass"}]

    def test_dropped_sends_are_reported_even_when_nothing_changes(self, saved, monkeypatch):
        """送り元ごと消えたセンドは、戻した結果が今と同じでも返す。"""
        no_send = re.sub(r"AUXRECV .*\n<AUXVOLENV\n(?:.*\n)*?>\n", "", BASS, count=1)
        assert "AUXRECV" not in no_send and "MIDIOUT" in no_send
        current = _state(_track("{B}", "Bass", 0, chunk=no_send))
        current["project"] = {"file": str(saved.parent.parent.parent / "song.rpp"), "resource": ""}
        monkeypatch.setattr(snap_ops, "_capture", lambda tr, budget=0: copy.deepcopy(current))
        tr = _Recorder()
        out = snap_ops.restore_snapshot(tr, "A", tracks=["Bass"], parts=["sends"])
        assert out["undo"] is None and tr.calls == []
        assert out["dropped_sends"] == [{"track": "Bass", "from_index": 0}]

    def test_volatile_plugin_alone_does_not_resend(self, saved, monkeypatch):
        """中身だけ毎回違うプラグインのトラックは送り直さず unverified_fx に返す。"""
        doc = snap_ops._read_doc(saved, snap_ops._read_index(saved)[0]["id"])
        cur_tracks = copy.deepcopy(doc["tracks"])
        for t in cur_tracks:
            if t["name"] == "Bass":
                t["chunk"] = t["chunk"].replace("bWNlcu5e7f4C", "XXXXXXXXXXXX")
                t["fx"] = [{"name": "Kontakt", "params": {}, "state_volatile": True}]
        current = {"tracks": cur_tracks, "tempo": doc["tempo"], "markers": doc["markers"],
                   "project": {"file": str(saved.parent.parent.parent / "song.rpp"),
                               "resource": ""}}
        monkeypatch.setattr(snap_ops, "_capture", lambda tr, budget=0: copy.deepcopy(current))

        tr = _Recorder()
        out = snap_ops.restore_snapshot(tr, "A", parts=["fx"])
        assert out["undo"] is None and tr.calls == []
        assert out["skipped_unchanged"] == 3  # Kick・Bass・マスター
        assert out["unverified_fx"] == [{"track": "Bass", "fx": "Kontakt"}]
        assert "reload_plugins" in out["unverified_note"]

        forced = snap_ops.restore_snapshot(tr, "A", parts=["fx"], reload_plugins=True)
        assert forced["restored"] == [{"track": "Bass", "parts": ["fx"]}]
        assert "unverified_fx" not in forced
        assert "bWNlcu5e7f4C" in tr.calls[-1]["lua"]

        # mix だけ戻すときは FX のチャンクは今のまま = 同じなので、unverified にも出さない
        mix = snap_ops.restore_snapshot(_Recorder(), "A", parts=["mix"])
        assert "unverified_fx" not in mix

    def test_nothing_to_do(self, saved, monkeypatch):
        doc = snap_ops._read_doc(saved, snap_ops._read_index(saved)[0]["id"])
        same = {"tracks": doc["tracks"], "tempo": doc["tempo"], "markers": doc["markers"],
                "project": {"file": str(saved.parent.parent.parent / "song.rpp"), "resource": ""}}
        monkeypatch.setattr(snap_ops, "_capture", lambda tr, budget=0: copy.deepcopy(same))
        tr = _Recorder()
        out = snap_ops.restore_snapshot(tr, "A")
        assert out["undo"] is None and tr.calls == []
        assert not [r for r in snap_ops._read_index(saved) if r["auto"]], "何もしないのに自動保存した"

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"parts": ["eq"]}, "知らない種類"),
            ({"tracks": ["Bass"], "remove_extra": True}, "remove_extra"),
            ({"tracks": ["Vox"]}, "ありません"),
        ],
    )
    def test_argument_errors(self, saved, kwargs, message):
        with pytest.raises(ValueError, match=message):
            snap_ops.restore_snapshot(_Recorder(), "A", **kwargs)


def test_measure_without_render_is_refused(monkeypatch):
    monkeypatch.setattr(snap_ops, "_capture", lambda tr, budget=0: pytest.fail("取ってはいけない"))
    with pytest.raises(ValueError, match="--no-render"):
        snap_ops.snapshot(_Recorder(), "save", measure=True, allow_render=False)


def test_lua_restore_template_formats():
    """% 書式で組むので、Lua のパターンの % がつぶれていないこと。"""
    text = snap_ops._RESTORE_LUA % {"plan": "{}"}
    assert '"@(%b{})@"' in text
