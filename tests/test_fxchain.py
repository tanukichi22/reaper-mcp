"""core/fxchain.py: チャンクの切り出し・見出しの読み取り・名前。"""

from __future__ import annotations

from pathlib import Path

import pytest

from reaper_mcp.core import fxchain

# 実機の .RfxChainの形。base64 は短くしてある
REAL_FILE = """\
BYPASS 0 0
<VST "VST: FabFilter Timeless 3 (FabFilter)" "FabFilter Timeless 3.dll" 0 "" 1177769075<565354463354>
  AAAQAAAA
>
FXID {411A6D74-FBC4-4366-863F-CAD7EB315589}
PRESETNAME "Default Setting"
WAK 0 0
BYPASS 1 0
<VST "VST: FabFilter Pro-R (FabFilter)" "FabFilter Pro-R.dll" 0 "" 1179669106<5653544650527266616266>
  Q29uY2VydCBIYWxsIExBAAAQAAAA
>
FXID {C3AFE507-A9A9-4FFC-88D1-EF014DBDAFC3}
PRESETNAME "Concert Hall LA"
WAK 0 0
"""

TRACK = """\
<TRACK {AAAA0000-0000-0000-0000-000000000001}
NAME "Vox"
<FXCHAIN_REC
BYPASS 0 0 0
<VST "VST: Input Trap (Test)" "trap.dll" 0 "" 0<>
>
FXID {REC00000-0000-0000-0000-000000000000}
>
<FXCHAIN
WNDRECT 0 0 0 0
SHOW 2
LASTSEL 1
DOCKED 0
BYPASS 0 0 0
<VST "VST: ReaEQ (Cockos)" reaeq.dll 0 "" 1919247729<>
  bmV0AAAA
>
FLOAT 100 100 400 300
FXID {11111111-0000-0000-0000-000000000001}
WAK 0 0
BYPASS 1 0 0
<JS utility/volume ""
0.000000 - - -
>
FXID {22222222-0000-0000-0000-000000000002}
WAK 0 0
>
<ITEM
<TAKEFX
BYPASS 0 0 0
<VST "VST: Take Trap (Test)" "trap.dll" 0 "" 0<>
>
>
>
>
"""


class TestExtract:
    def test_only_the_track_fx_chain(self):
        blocks = fxchain.extract_fx_blocks(TRACK)
        assert [b.guid for b in blocks] == [
            "{11111111-0000-0000-0000-000000000001}",
            "{22222222-0000-0000-0000-000000000002}",
        ]
        text = fxchain.chain_text(blocks)
        assert "Trap" not in text, "入力 FX やアイテムの FX を拾った"

    def test_window_state_is_dropped(self):
        text = fxchain.chain_text(fxchain.extract_fx_blocks(TRACK))
        assert text.startswith("BYPASS 0 0 0\n")
        for header in ("WNDRECT", "SHOW", "LASTSEL", "DOCKED"):
            assert header not in text

    def test_open_windows_do_not_reopen(self):
        text = fxchain.chain_text(fxchain.extract_fx_blocks(TRACK))
        assert "FLOATPOS 100 100 400 300" in text
        assert "\nFLOAT " not in text

    def test_no_fx(self):
        assert fxchain.extract_fx_blocks('<TRACK\nNAME "x"\n>\n') == []

    def test_what_is_saved_reads_back(self):
        text = fxchain.chain_text(fxchain.extract_fx_blocks(TRACK))
        fx = fxchain.read_chain_fx(text)
        assert [(f.name, f.bypassed) for f in fx] == [
            ("VST: ReaEQ (Cockos)", False),
            ("JS: utility/volume", True),
        ]


class TestRead:
    def test_real_file(self):
        fx = fxchain.read_chain_fx(REAL_FILE)
        assert [f.name for f in fx] == [
            "VST: FabFilter Timeless 3 (FabFilter)",
            "VST: FabFilter Pro-R (FabFilter)",
        ]
        assert [f.bypassed for f in fx] == [False, True]

    def test_crlf(self):
        assert len(fxchain.read_chain_fx(REAL_FILE.replace("\n", "\r\n"))) == 2

    def test_instrument(self):
        fx = fxchain.read_chain_fx('BYPASS 0 0\n<VST "VST3i: SampleTank 4 (IK)" x 0 "" 0<>\n>\n')
        assert fx[0].instrument is True
        assert fxchain.read_chain_fx(REAL_FILE)[0].instrument is False

    @pytest.mark.parametrize(
        "full,short",
        [
            ("VST3: Pro-Q 3 (FabFilter)", "Pro-Q 3"),
            ("VSTi: ReaSynth (Cockos)", "ReaSynth"),
            ("JS: utility/volume", "utility/volume"),
            ("Container", "Container"),
        ],
    )
    def test_short_name(self, full, short):
        assert fxchain.short_fx_name(full) == short


class TestName:
    @pytest.mark.parametrize(
        "raw,want",
        [
            ("vocal", "vocal"),
            (" vocal ", "vocal"),
            ("vocal.RfxChain", "vocal"),
            ("vocal.rfxchain", "vocal"),
            ("vocal\\lead", "vocal/lead"),
            ("日本語 ボーカル", "日本語 ボーカル"),
        ],
    )
    def test_accepted(self, raw, want):
        assert fxchain.normalize_chain_name(raw) == want

    @pytest.mark.parametrize(
        "raw", ["", "  ", "../x", "a/../b", "/abs", "C:/x", "a//b", "a?", "con", "a/nul.txt", "x."]
    )
    def test_refused(self, raw):
        with pytest.raises(ValueError):
            fxchain.normalize_chain_name(raw)

    def test_not_a_string(self):
        with pytest.raises(TypeError):
            fxchain.normalize_chain_name(3)


def _put(root: Path, name: str, text: str = REAL_FILE) -> None:
    path = root / "FXChains" / f"{name}.RfxChain"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class TestListAndResolve:
    def test_empty_when_there_is_no_folder(self, tmp_path: Path):
        assert fxchain.list_chains(tmp_path) == []

    def test_subfolders_and_notes(self, tmp_path: Path):
        _put(tmp_path, "vocal/lead")
        _put(tmp_path, "Bass")
        (tmp_path / "FXChains" / "readme.txt").write_text("x")
        fxchain.save_note(tmp_path, "vocal/lead", "自分の声用")
        chains = fxchain.list_chains(tmp_path)
        assert [c.name for c in chains] == ["Bass", "vocal/lead"]
        assert chains[1].relpath == "vocal/lead.RfxChain"
        assert chains[1].summary() == {
            "name": "vocal/lead",
            "fx": ["FabFilter Timeless 3", "FabFilter Pro-R"],
            "note": "自分の声用",
        }

    def test_resolve(self, tmp_path: Path):
        _put(tmp_path, "vocal/lead")
        _put(tmp_path, "vocal/back")
        _put(tmp_path, "keys/lead")
        _put(tmp_path, "piano")
        chains = fxchain.list_chains(tmp_path)
        assert fxchain.resolve_chain(chains, "PIANO").name == "piano"
        assert fxchain.resolve_chain(chains, "vocal/lead").name == "vocal/lead"
        assert fxchain.resolve_chain(chains, "back").name == "vocal/back", "ファイル名だけで一意なら当てる"
        with pytest.raises(ValueError, match="複数のフォルダ"):
            fxchain.resolve_chain(chains, "lead")
        with pytest.raises(ValueError, match="候補: vocal/back / vocal/lead"):
            fxchain.resolve_chain(chains, "voc")
        with pytest.raises(ValueError, match="保存済み: keys/lead"):
            fxchain.resolve_chain(chains, "drums")

    def test_resolve_with_nothing_saved(self):
        with pytest.raises(ValueError, match="save_chain"):
            fxchain.resolve_chain([], "vocal")


class TestWrite:
    def test_write_and_refuse_to_overwrite(self, tmp_path: Path):
        path, existed = fxchain.write_chain(tmp_path, "vocal/lead", REAL_FILE, overwrite=False)
        assert path == tmp_path / "FXChains" / "vocal" / "lead.RfxChain"
        assert existed is False
        with pytest.raises(ValueError, match="既にあります.*Pro-R"):
            fxchain.write_chain(tmp_path, "vocal/lead", "x", overwrite=False)
        _, existed = fxchain.write_chain(tmp_path, "vocal/lead", "BYPASS 0 0\n", overwrite=True)
        assert existed is True
        assert path.read_text(encoding="utf-8") == "BYPASS 0 0\n"
        assert [p.name for p in path.parent.iterdir()] == ["lead.RfxChain"], "一時ファイルが残った"

    def test_list_sees_the_rewrite(self, tmp_path: Path):
        fxchain.write_chain(tmp_path, "v", REAL_FILE, overwrite=False)
        assert len(fxchain.list_chains(tmp_path)[0].fx) == 2
        fxchain.write_chain(tmp_path, "v", REAL_FILE.split("BYPASS 1")[0], overwrite=True)
        assert len(fxchain.list_chains(tmp_path)[0].fx) == 1

    def test_notes(self, tmp_path: Path):
        fxchain.save_note(tmp_path, "v", "a")
        assert fxchain.load_notes(tmp_path) == {"v": {"note": "a"}}
        fxchain.save_note(tmp_path, "v", "")
        assert fxchain.load_notes(tmp_path) == {}

    def test_broken_notes_do_not_break_anything(self, tmp_path: Path):
        (tmp_path / fxchain.NOTES_RELPATH).parent.mkdir(parents=True)
        (tmp_path / fxchain.NOTES_RELPATH).write_text("{not json", encoding="utf-8")
        _put(tmp_path, "v")
        assert fxchain.list_chains(tmp_path)[0].note is None
