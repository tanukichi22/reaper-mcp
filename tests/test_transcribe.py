"""採譜。REAPER も GPU も不要な層。"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

from reaper_mcp.analysis.result import estimate
from reaper_mcp.core.units import note_name, parse_note
from reaper_mcp.ops.midi import _normalize_notes
from reaper_mcp.transcribe.chords import (
    assign_to_beats,
    format_chord,
    group_bar_chords,
    idx_to_voca,
    summary_chords,
)
from reaper_mcp.transcribe.notes import curve_to_notes, midi_from_hz
from reaper_mcp.transcribe.timegrid import (
    build_grid,
    format_len,
    parse_bars,
    seconds_to_mbt,
)


def _grid_4_4(*, pickup: bool = False):
    if pickup:
        beats = [0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0]
        downs = [0.5, 2.5]
        return build_grid(beats, downs, 4.5)
    beats = [i * 0.5 for i in range(16)]
    downs = [0.0, 2.0, 4.0, 6.0]
    return build_grid(beats, downs, 8.0)


class TestTimegrid:
    def test_first_bar_is_one(self):
        grid = _grid_4_4()
        assert seconds_to_mbt(0.0, grid) == "1.1.0"
        assert grid.bars[0].n_beats == 4
        assert grid.time_signature == "4/4"
        assert grid.pickup is False

    def test_mid_bar_maps_to_beat(self):
        grid = _grid_4_4()
        assert seconds_to_mbt(0.5, grid) == "1.2.0"
        assert seconds_to_mbt(2.0, grid) == "2.1.0"

    def test_pickup_shifts_bar_one(self):
        grid = _grid_4_4(pickup=True)
        assert grid.pickup is True
        assert grid.bars[0].pickup is True
        assert seconds_to_mbt(0.0, grid).startswith("1.")
        assert seconds_to_mbt(0.5, grid) == "2.1.0"

    def test_tempo_from_median_interval(self):
        grid = _grid_4_4()
        assert grid.tempo_bpm == 120.0
        assert grid.tempo_stable is True

    def test_format_len_matches_write_midi(self):
        assert format_len(4.0, bar_beats=4) == "1 bar"
        assert format_len(2.0) == "2 beats"
        assert format_len(1.0) == "1 beat"
        assert format_len(0.5) == "1/8"
        assert format_len(0.25) == "1/16"
        from reaper_mcp.core.units import parse_duration

        for spec in ("1 bar", "2 beats", "1/8", "1/16", "1/8t"):
            parse_duration(spec)

    def test_parse_bars(self):
        assert parse_bars("17-24", 64) == (17, 24)
        assert parse_bars(None, 8) == (1, 8)
        with pytest.raises(ValueError, match="1 始まり"):
            parse_bars("0-2", 8)


class TestChords:
    def test_all_qualities_round_trip_the_table(self):
        expected = {
            "C": "C",
            "C:min": "Cm",
            "C:dim": "Cdim",
            "C:aug": "Caug",
            "C:min6": "Cm6",
            "C:maj6": "C6",
            "C:min7": "Cm7",
            "C:minmaj7": "CmMaj7",
            "C:maj7": "Cmaj7",
            "C:7": "C7",
            "C:dim7": "Cdim7",
            "C:hdim7": "Cm7b5",
            "C:sus2": "Csus2",
            "C:sus4": "Csus4",
            "N": "N",
            "X": "X",
        }
        for src, out in expected.items():
            assert format_chord(src) == out

    def test_root_uses_pitch_classes(self):
        assert format_chord("A#:min7") == "Bbm7"
        assert format_chord("G:7", bass_pc=11) == "G7/B"

    def test_voca_has_170_classes(self):
        table = idx_to_voca()
        assert len(table) == 170
        assert table[168] == "X" and table[169] == "N"

    def test_segments_become_bar_chords(self):
        grid = _grid_4_4()
        segments = [
            {"start": 0.0, "end": 2.0, "chord": "A:min7", "prob": 0.9},
            {"start": 2.0, "end": 3.0, "chord": "F:maj", "prob": 0.8},
            {"start": 3.0, "end": 4.0, "chord": "G:maj", "prob": 0.8},
        ]
        assigned = assign_to_beats(segments, grid)
        grouped = group_bar_chords(assigned, grid)
        assert summary_chords(grouped, 1) == "Am7"
        assert summary_chords(grouped, 2) == "F G"
        assert grouped[0]["len"] == "1 bar"


class TestNotes:
    def test_c4_from_hz(self):
        assert round(midi_from_hz(261.63)) == 60

    def test_stable_pitch_becomes_one_note(self):
        grid = _grid_4_4()
        hop = 0.01
        times = [i * hop for i in range(50)]
        hz = [440.0] * 50
        conf = [0.8] * 50
        rms = [0.1] * 50
        notes = curve_to_notes(times, hz, conf, rms, grid)
        assert notes
        # 440 Hz = MIDI 69 = A3（C3 = 60 固定。科学ピッチの A4 ではない）
        assert all(n["note"] == "A3" for n in notes)
        _normalize_notes(notes)

    def test_semitone_change_splits(self):
        grid = _grid_4_4()
        hop = 0.01
        times = [i * hop for i in range(80)]
        hz = [440.0] * 40 + [523.25] * 40
        notes = curve_to_notes(times, hz, [0.8] * 80, [0.1] * 80, grid)
        names = [n["note"] for n in notes]
        assert "A3" in names and "C4" in names


class TestKeyFromChords:
    def test_am_progression_ranks_a_minor(self):
        from reaper_mcp.transcribe.chords import estimate_from_chords

        assigned = [
            {"chord": "A:min"},
            {"chord": "A:min"},
            {"chord": "F:maj"},
            {"chord": "G:maj"},
            {"chord": "A:min"},
            {"chord": "A:min"},
            {"chord": "F:maj"},
            {"chord": "G:maj"},
        ]
        result = estimate_from_chords(assigned)
        assert result is not None
        assert result["method"] == "chords+chroma"
        assert result["candidates"][0]["key"] == "A minor"


class TestStructure:
    def test_repeating_blocks_get_the_same_label(self):
        pytest.importorskip("numpy")
        from reaper_mcp.transcribe.structure import label_sections

        a = [1.0, 0.0, 0.0, 0.2]
        b = [0.0, 1.0, 0.0, 0.8]
        features = [a] * 8 + [b] * 8 + [a] * 8 + [b] * 8
        vocals = [False] * 8 + [True] * 8 + [False] * 8 + [True] * 8
        energy = [0.1] * 8 + [0.9] * 8 + [0.1] * 8 + [0.9] * 8
        chords = ["Am"] * 8 + ["F"] * 8 + ["Am"] * 8 + ["F"] * 8
        sections = label_sections(features, vocals=vocals, energy=energy, chords=chords)
        labels = [s["label"] for s in sections]
        assert len(set(labels)) >= 2
        assert labels[0] == labels[2]


class TestProtocol:
    def test_get_part_notes_pass_write_midi(self):
        notes = [
            {"note": "E4", "start": "17.1.0", "len": "1/8"},
            {"note": "G4", "len": "1/8"},
            {"note": "A4", "start": "17.2.0", "len": "1/4"},
        ]
        _normalize_notes(notes)

    def test_key_and_tempo_shapes(self):
        tempo = estimate(
            [{"bpm": 128.0}],
            confidence="high",
            method="beat_this",
            double_or_half=False,
        )
        assert tempo["double_or_half"] is False
        key = estimate(
            [{"key": "A minor", "score": 0.82}],
            confidence="mid",
            method="chords+chroma",
        )
        assert key["method"] == "chords+chroma"

    def test_note_name_round_trips(self):
        for n in range(128):
            assert parse_note(note_name(n)) == n


class TestJobs:
    def _env(self, tmp_path: Path, monkeypatch, mode: str = "done"):
        monkeypatch.setenv("REAPER_MCP_CACHE", str(tmp_path / "cache"))
        worker = Path(__file__).resolve().parent / "fake_transcribe_worker.py"
        monkeypatch.setenv(
            "REAPER_MCP_TRANSCRIBE_WORKER",
            __import__("json").dumps([sys.executable, str(worker)]),
        )
        monkeypatch.setenv("FAKE_TRANSCRIBE_MODE", mode)
        return tmp_path / "song.wav"

    def _wav(self, path: Path, tag: bytes = b"aaaa") -> Path:
        path.write_bytes(b"RIFF" + tag + b"WAVEfmt ")
        return path

    def test_pid_alive_tells_finished_processes_apart(self):
        import subprocess

        from reaper_mcp.transcribe import jobs

        proc = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
        try:
            assert jobs._pid_alive(proc.pid)
        finally:
            proc.communicate(b"\n")
        assert not jobs._pid_alive(proc.pid)

    def test_write_json_waits_for_a_reader(self, tmp_path):
        """読まれている最中の置き換えは Windows では拒否される。少し待って書く。"""
        import threading

        from reaper_mcp.transcribe.cache import read_json, write_json

        path = tmp_path / "status.json"
        write_json(path, {"n": 1})
        fh = path.open("rb")
        timer = threading.Timer(0.2, fh.close)
        timer.start()
        try:
            write_json(path, {"n": 2})
        finally:
            timer.join()
        assert read_json(path) == {"n": 2}

    def test_killed_worker_is_reported(self, tmp_path, monkeypatch):
        """status を書けずに落ちた worker を「実行中」と言い続けない。"""
        import os
        import signal

        from reaper_mcp.transcribe import jobs
        from reaper_mcp.transcribe.cache import job_dir

        song = self._wav(self._env(tmp_path, monkeypatch, "sleep"))
        first = jobs.analyze_song(str(song))
        pid = int((job_dir(first["id"]) / "pid").read_text("utf-8"))
        os.kill(pid, signal.SIGTERM)
        deadline = time.time() + 8
        while jobs._pid_alive(pid) and time.time() < deadline:
            time.sleep(0.05)
        with pytest.raises(ValueError, match="途中で止まりました"):
            jobs.analyze_song(str(song))

    def test_running_then_done(self, tmp_path, monkeypatch):
        from reaper_mcp.transcribe import jobs

        song = self._wav(self._env(tmp_path, monkeypatch, "done"))
        first = jobs.analyze_song(str(song))
        assert first["status"] in ("running", "done")
        deadline = time.time() + 8
        result = first
        while result.get("status") != "done":
            if time.time() > deadline:
                pytest.fail(f"終わらない: {result}")
            time.sleep(0.05)
            result = jobs.analyze_song(str(song))
        assert result["key"]["method"] == "chords+chroma"
        assert result["tempo"]["method"] == "beat_this"
        part = jobs.get_part(result["id"], "melody", "1-1")
        assert part["notes"]
        _normalize_notes(part["notes"])
        chords = jobs.get_part(result["id"], "chords", "1-2")
        assert chords["chords"][0]["chord"] == "Am7"

    def test_get_part_while_running(self, tmp_path, monkeypatch):
        from reaper_mcp.transcribe import jobs

        song = self._wav(self._env(tmp_path, monkeypatch, "sleep"))
        monkeypatch.setenv("FAKE_TRANSCRIBE_SLEEP", "3")
        running = jobs.analyze_song(str(song))
        if running["status"] == "running":
            with pytest.raises(ValueError, match="終わっていません"):
                jobs.get_part(running["id"], "melody")

    def test_second_song_is_refused(self, tmp_path, monkeypatch):
        from reaper_mcp.transcribe import jobs

        a = self._wav(self._env(tmp_path, monkeypatch, "sleep"), b"1111")
        monkeypatch.setenv("FAKE_TRANSCRIBE_SLEEP", "3")
        first = jobs.analyze_song(str(a))
        b = self._wav(tmp_path / "other.wav", b"zzzz")
        if first["status"] == "running":
            with pytest.raises(ValueError, match="別の曲"):
                jobs.analyze_song(str(b))

    def test_crash_has_next_step(self, tmp_path, monkeypatch):
        from reaper_mcp.transcribe import jobs

        song = self._wav(self._env(tmp_path, monkeypatch, "crash"))
        first = jobs.analyze_song(str(song))
        deadline = time.time() + 8
        with pytest.raises(ValueError, match="呼び直してください") as caught:
            while True:
                if time.time() > deadline:
                    raise AssertionError("クラッシュが届かない")
                time.sleep(0.05)
                jobs.analyze_song(str(song))
        assert "わざと落ちた" in str(caught.value) or "止まりました" in str(caught.value)


class TestImportBoundary:
    def test_server_does_not_load_torch_or_worker(self):
        had_torch = "torch" in sys.modules
        from reaper_mcp.server import build_server
        from tests.fakes import FakeTransport

        build_server(FakeTransport())
        if not had_torch:
            assert "torch" not in sys.modules
        assert "reaper_mcp.transcribe.worker" not in sys.modules
        assert "reaper_mcp.transcribe.third_party.btc.model" not in sys.modules
        assert "reaper_mcp.transcribe.third_party.rmvpe.model" not in sys.modules

    def test_missing_extra_lists_transcribe_when_torch_absent(self):
        from reaper_mcp.server import make_context
        from reaper_mcp.tools.registry import missing_extra_tools
        from reaper_mcp.transcribe import available

        names = {s.name for s in missing_extra_tools(make_context(None, profile="compose"))}
        if available():
            assert not names
        else:
            assert names == {"analyze_song", "get_part"}

    def test_tools_follow_torch(self):
        from reaper_mcp.server import exposed_tools
        from reaper_mcp.transcribe import available

        names = {s.name for s in exposed_tools()}
        if available():
            assert {"analyze_song", "get_part"} <= names
        else:
            assert "analyze_song" not in names
            assert "get_part" not in names

    def test_mix_profile_hides_transcribe_even_with_torch(self):
        from reaper_mcp.server import exposed_tools

        names = {s.name for s in exposed_tools(profile="mix")}
        assert "analyze_song" not in names
        assert "get_part" not in names


def test_分離は_ffmpeg_が無くても始められる(tmp_path, monkeypatch):
    import sys
    import types

    from reaper_mcp.transcribe import separate

    class FakeSeparator:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.check_ffmpeg_installed()

        def check_ffmpeg_installed(self):
            raise FileNotFoundError("ffmpeg")

        def load_model(self, model_filename):
            self.model = model_filename

    package = types.ModuleType("audio_separator")
    module = types.ModuleType("audio_separator.separator")
    module.Separator = FakeSeparator
    monkeypatch.setitem(sys.modules, "audio_separator", package)
    monkeypatch.setitem(sys.modules, "audio_separator.separator", module)

    sep = separate._load_separator(tmp_path)
    assert sep.model == separate.HTDEMUCS_NAME
    assert sep.kwargs["use_soundfile"] is True


def test_mp3_は_wav_に直してから分離する(tmp_path):
    sf = pytest.importorskip("soundfile")
    np = pytest.importorskip("numpy")
    pytest.importorskip("librosa")
    from reaper_mcp.transcribe import separate

    tone = np.sin(np.arange(44100) * 0.05).astype("float32") * 0.5
    wav, mp3 = tmp_path / "a.wav", tmp_path / "a.mp3"
    sf.write(str(wav), tone, 44100, subtype="PCM_16")
    sf.write(str(mp3), tone, 44100, format="MP3")

    assert separate._separable(wav, tmp_path) == wav
    converted = separate._separable(mp3, tmp_path)
    assert converted.suffix == ".wav"
    assert sf.info(str(converted)).subtype == "PCM_16"
