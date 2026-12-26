"""解析のテスト。REAPER 不要。

- ``key.py`` / ``tempo.py`` / ``result.py`` は依存なしで走る。**採譜も使うので、ここで形を縛る**
- ``audio.py`` は numpy で合成した信号で数値を縛る。numpy / soundfile が無ければ skip

合成信号での値なので、実際の曲では当たり方が変わりうる。ここで守るのは
「帯域に入れた正弦波がその帯域に出る」「倍・半分の組に正解が入る」「素直な進行のキーが 1 位」まで。
"""

from __future__ import annotations

import pytest

from reaper_mcp.analysis import INSTALL_HINT, missing_dependency
from reaper_mcp.analysis.key import (
    MAJOR_PROFILE,
    MINOR_PROFILE,
    estimate_key,
    key_name,
    key_relation,
    parse_key,
)
from reaper_mcp.analysis.result import estimate
from reaper_mcp.analysis.tempo import double_or_half_pair, tempo_estimate, tempos_match

# --------------------------------------------------------------------- キー（依存なし）


class TestKeyNames:
    @pytest.mark.parametrize("mode", ["major", "minor"])
    def test_every_key_round_trips(self, mode):
        for tonic in range(12):
            assert parse_key(key_name(tonic, mode)) == (tonic, mode)

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("A minor", (9, "minor")),
            ("Ab major", (8, "major")),
            ("G# major", (8, "major")),
            ("Am", (9, "minor")),
            ("F#m", (6, "minor")),
            ("c", (0, "major")),
            ("B♭ minor", (10, "minor")),
            ("Cb major", (11, "major")),
        ],
    )
    def test_spellings(self, text, expected):
        assert parse_key(text) == expected

    def test_names_prefer_the_usual_spelling(self):
        assert key_name(8, "major") == "Ab major"
        assert key_name(1, "minor") == "C# minor"
        assert key_name(9, "minor") == "A minor"

    def test_nonsense_is_refused(self):
        with pytest.raises(ValueError, match="解釈できません"):
            parse_key("H major")


class TestKeyRelation:
    @pytest.mark.parametrize(
        ("a", "b", "relation"),
        [
            ("C major", "C major", "same"),
            ("F# major", "Gb major", "same"),    # 表記ゆれは音高で吸収する
            ("C major", "A minor", "relative"),
            ("A minor", "C major", "relative"),
            ("Eb minor", "Gb major", "relative"),
            ("A minor", "A major", "parallel"),
            ("C major", "G major", "different"),  # 5 度は取り違えやすいが、関係としては別
            ("A minor", "E minor", "different"),
        ],
    )
    def test_relations(self, a, b, relation):
        assert key_relation(a, b) == relation


class TestEstimateKey:
    def test_the_profile_itself_is_its_key(self):
        for tonic in range(12):
            for mode, profile in (("major", MAJOR_PROFILE), ("minor", MINOR_PROFILE)):
                weights = [profile[(pc - tonic) % 12] for pc in range(12)]
                result = estimate_key(weights)
                assert result["candidates"][0]["key"] == key_name(tonic, mode)
                assert result["candidates"][0]["score"] == pytest.approx(1.0)

    def test_shape_is_shared_with_p4(self):
        """返り値の形。採譜もここを読むので、キーを増やす・減らすときはテストごと直す。"""
        result = estimate_key(MAJOR_PROFILE)
        assert set(result) == {"candidates", "confidence", "method"}
        assert result["method"] == "chroma"
        assert len(result["candidates"]) == 3
        assert all(set(c) == {"key", "score"} for c in result["candidates"])
        assert result["confidence"] in ("high", "mid", "low")

    def test_counts_of_midi_notes_work_too(self):
        """MIDI の音高を 12 半音に畳んだものも同じ関数に通せる。"""
        counts = [0.0] * 12
        # C メジャースケールを 2 周、主和音の音を多めに
        for note in [60, 62, 64, 65, 67, 69, 71, 72] * 2 + [60, 64, 67] * 3:
            counts[note % 12] += 1
        result = estimate_key(counts, method="midi")
        assert result["candidates"][0]["key"] == "C major"
        assert result["method"] == "midi"

    def test_flat_weights_estimate_nothing(self):
        assert estimate_key([1.0] * 12) is None
        assert estimate_key([0.0] * 12) is None

    def test_wrong_length_is_refused(self):
        with pytest.raises(ValueError, match="12"):
            estimate_key([1.0] * 11)

    def test_ambiguous_weights_are_low(self):
        # C major と G major の共通音だけ（F と F# が無い）→ 候補が割れる
        weights = [1, 0, 1, 0, 1, 0, 0, 1, 0, 1, 0, 1]
        assert estimate_key(weights)["confidence"] != "high"


class TestEstimateShape:
    def test_confidence_is_three_levels(self):
        with pytest.raises(ValueError, match="confidence"):
            estimate([{"bpm": 120.0}], confidence="certain", method="autocorr")

    def test_unknown_method_is_refused(self):
        with pytest.raises(ValueError, match="method"):
            estimate([{"bpm": 120.0}], confidence="high", method="guess")

    def test_empty_candidates_are_refused(self):
        with pytest.raises(ValueError, match="空"):
            estimate([], confidence="low", method="chroma")

    def test_double_or_half_only_when_given(self):
        assert "double_or_half" not in estimate([{"key": "C major"}], confidence="low", method="chroma")


# ------------------------------------------------------------------- テンポ（依存なし）


class TestTempoPair:
    @pytest.mark.parametrize(
        ("bpm", "pair"),
        [
            (128.0, (64.0, 128.0)),
            (64.0, (64.0, 128.0)),
            (70.0, (70.0, 140.0)),
            (140.0, (70.0, 140.0)),
            (174.0, (87.0, 174.0)),
            (60.0, (60.0, 120.0)),
            (120.0, (60.0, 120.0)),
            (200.0, (100.0, 200.0)),
            (45.0, (90.0, 180.0)),
        ],
    )
    def test_pair(self, bpm, pair):
        assert double_or_half_pair(bpm) == pytest.approx(pair)

    def test_estimate_has_no_score_and_says_double_or_half(self):
        """どちらが正しいかは決まらないので score を付けない。"""
        result = tempo_estimate(128.4, confidence="high")
        assert result == {
            "candidates": [{"bpm": 64.2}, {"bpm": 128.4}],
            "confidence": "high",
            "method": "autocorr",
            "double_or_half": True,
        }

    def test_match_across_octaves(self):
        """片方が 70 / 140、もう片方が 140 / 280 でも一致。"""
        assert tempos_match([70.0, 140.0], [140.0, 280.0])
        assert tempos_match(tempo_estimate(128.0, confidence="high"), tempo_estimate(64.5, confidence="low"))

    def test_tolerance_is_three_percent(self):
        assert tempos_match([100.0], [103.0])
        assert not tempos_match([100.0], [104.0])
        assert not tempos_match([90.0, 180.0], [120.0, 240.0])  # 2/3 は一致ではない


# -------------------------------------------------------------- 依存の有無


def test_install_hint_tells_how_to_fix():
    assert 'uv pip install -e ".[analysis]"' in INSTALL_HINT
    assert "ラウドネスとトゥルーピークはこのままで測れます" in INSTALL_HINT


def test_missing_dependency_is_none_or_the_hint():
    reason = missing_dependency()
    assert reason is None or reason.startswith(INSTALL_HINT)


def test_server_starts_without_numpy():
    """[analysis] 無しでもサーバは起動し、analyze_audio は出る。

    numpy を import する行がサーバの経路に 1 つでも混ざると、既定のインストールで起動しなくなる。
    このテストの環境には numpy が入っていることが多いので、子プロセスで import を塞いで確かめる。
    """
    import subprocess
    import sys

    code = "\n".join(
        [
            "import sys",
            "sys.modules['numpy'] = None",
            "sys.modules['soundfile'] = None",
            "import asyncio",
            "from reaper_mcp.server import build_server",
            "from reaper_mcp.analysis import missing_dependency",
            "from tests.fakes import FakeTransport",
            "names = {t.name for t in asyncio.run(build_server(FakeTransport()).list_tools())}",
            "assert 'analyze_audio' in names, names",
            "assert missing_dependency().startswith('スペクトル'), missing_dependency()",
            "print('ok')",
        ]
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, encoding="utf-8")
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "ok"


# ------------------------------------------------------------ 音声（numpy / soundfile）

np = pytest.importorskip("numpy", reason="[analysis]（numpy）が無い")
sf = pytest.importorskip("soundfile", reason="[analysis]（soundfile）が無い")

from reaper_mcp.analysis import audio  # noqa: E402

SR = 44100
RNG = np.random.default_rng(7)


def _write(path, x, *, channels=2, subtype="FLOAT"):
    data = np.stack([x] * channels, axis=1) if channels > 1 else x
    sf.write(path, data, SR, subtype=subtype)
    return str(path)


def _sine(freq, seconds, amp=0.3):
    t = np.arange(int(seconds * SR)) / SR
    return (amp * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def _pink(seconds):
    n = int(seconds * SR)
    spec = np.fft.rfft(RNG.standard_normal(n))
    freqs = np.fft.rfftfreq(n, 1 / SR)
    freqs[0] = freqs[1]
    x = np.fft.irfft(spec / np.sqrt(freqs), n)
    return (x / np.abs(x).max() * 0.5).astype(np.float32)


def _add(buf, sound, at):
    i = int(at * SR)
    j = min(buf.size, i + sound.size)
    if i < buf.size:
        buf[i:j] += sound[: j - i]


def _kick():
    t = np.arange(int(0.25 * SR)) / SR
    return np.sin(2 * np.pi * (50 + 80 * np.exp(-t * 30)) * t) * np.exp(-t * 12)


def _snare():
    t = np.arange(int(0.15 * SR)) / SR
    return (RNG.standard_normal(t.size) * 0.6 + np.sin(2 * np.pi * 190 * t) * 0.4) * np.exp(-t * 25)


def _hat():
    t = np.arange(int(0.04 * SR)) / SR
    return np.diff(RNG.standard_normal(t.size), prepend=0) * 0.25 * np.exp(-t * 90)


def _drums(bpm, seconds, pattern, *, hats=8, beats_per_bar=4):
    """pattern は (16 分音符の位置, "k" / "s")。hats は 1 小節（4 拍換算）あたりのハイハット数。"""
    buf = np.zeros(int(seconds * SR))
    beat = 60.0 / bpm
    bar = beat * beats_per_bar
    t = 0.0
    while t < seconds:
        for step, what in pattern:
            _add(buf, _kick() if what == "k" else _snare(), t + step * beat / 4)
        for h in range(beats_per_bar * hats // 4):
            _add(buf, _hat(), t + h * beat * 4 / hats)
        t += bar
    return (buf / np.abs(buf).max() * 0.7).astype(np.float32)


def _clicks(bpm, seconds):
    buf = np.zeros(int(seconds * SR))
    click = _sine(1000, 0.01, amp=1.0)
    t = 0.0
    while t < seconds:
        _add(buf, click, t)
        t += 60.0 / bpm
    return buf.astype(np.float32)


def _tone(midi, seconds):
    t = np.arange(int(seconds * SR)) / SR
    f = 440.0 * 2 ** ((midi - 69) / 12)
    return sum(np.sin(2 * np.pi * f * k * t) / k**1.5 for k in (1, 2, 3, 4))


def _progression(chords, seconds_each=2.0, repeats=4):
    """chords は (ベースの MIDI 番号, [三和音]) の列。"""
    parts = []
    for _ in range(repeats):
        for root, triad in chords:
            c = sum(_tone(n, seconds_each) for n in triad) + 1.2 * _tone(root - 12, seconds_each)
            ramp = np.minimum(1, np.arange(c.size) / 2000) * np.minimum(1, (c.size - np.arange(c.size)) / 2000)
            parts.append(c * ramp)
    x = np.concatenate(parts)
    return (x / np.abs(x).max() * 0.7).astype(np.float32)


def _contains(tempo, bpm):
    return any(abs(c["bpm"] - bpm) <= 0.03 * bpm for c in tempo["candidates"])


class TestBands:
    @pytest.mark.parametrize(
        ("freq", "band"),
        [(40, "sub"), (80, "low"), (350, "low_mid"), (1000, "mid"),
         (3000, "high_mid"), (5000, "presence"), (9000, "air")],
    )
    def test_a_sine_lands_in_its_band(self, tmp_path, freq, band):
        path = _write(tmp_path / "sine.wav", _sine(freq, 3.0), channels=1, subtype="PCM_24")
        bands = audio.analyze_file(path, features=["spectrum"])["spectrum"]["bands_db"]
        assert list(bands) == [name for name, _, _ in audio.BANDS]
        assert bands[band] == pytest.approx(0.0, abs=0.2)
        assert all(v < -30 for name, v in bands.items() if name != band), bands

    def test_no_negative_zero(self, tmp_path):
        path = _write(tmp_path / "sine.wav", _sine(1000, 3.0), channels=1)
        bands = audio.analyze_file(path, features=["spectrum"])["spectrum"]["bands_db"]
        assert str(bands["mid"]) == "0.0"

    def test_balance_ignores_overall_level(self, tmp_path):
        """全体比なので、音量を 20 dB 変えても帯域の値は変わらない。"""
        x = _pink(10.0)
        loud = audio.analyze_file(_write(tmp_path / "loud.wav", x), features=["spectrum"])
        quiet = audio.analyze_file(_write(tmp_path / "quiet.wav", x * 0.1), features=["spectrum"])
        assert loud["spectrum"]["bands_db"] == quiet["spectrum"]["bands_db"]

    def test_pink_noise_tilts_minus_three(self, tmp_path):
        path = _write(tmp_path / "pink.wav", _pink(20.0))
        result = audio.analyze_file(path)
        assert result["spectrum"]["tilt_db_per_oct"] == pytest.approx(-3.0, abs=0.2)
        # テンポもキーも「無い」と読める
        assert result["tempo"]["confidence"] == "low"
        assert result["key"]["confidence"] == "low"


class TestTempo:
    def test_clicks(self, tmp_path):
        tempo = audio.analyze_file(_write(tmp_path / "c.wav", _clicks(128, 30.0)), features=["tempo"])["tempo"]
        assert tempo["double_or_half"] is True
        assert _contains(tempo, 128)
        assert tempo["confidence"] == "high"

    @pytest.mark.parametrize(
        ("name", "bpm", "pattern", "options"),
        [
            ("house", 128, [(0, "k"), (4, "k"), (8, "k"), (12, "k"), (4, "s"), (12, "s")], {}),
            ("rock", 120, [(0, "k"), (6, "k"), (8, "k"), (4, "s"), (12, "s")], {}),
            ("waltz", 90, [(0, "k"), (4, "s"), (8, "s")], {"hats": 0, "beats_per_bar": 3}),
            ("dnb", 174, [(0, "k"), (10, "k"), (4, "s"), (12, "s")], {}),
            # ゆっくりの曲は 1 位が倍になる。それでも組には入る
            ("ballad", 70, [(0, "k"), (8, "k"), (4, "s"), (12, "s")], {}),
            ("ballad16", 66, [(0, "k"), (8, "k"), (4, "s"), (12, "s")], {"hats": 16}),
        ],
    )
    def test_the_pair_contains_the_tempo(self, tmp_path, name, bpm, pattern, options):
        x = _drums(bpm, 30.0, pattern, **options)
        tempo = audio.analyze_file(_write(tmp_path / f"{name}.wav", x), features=["tempo"])["tempo"]
        assert _contains(tempo, bpm), tempo
        slow, fast = (c["bpm"] for c in tempo["candidates"])
        assert fast == pytest.approx(2 * slow, abs=0.11)

    def test_a_steady_tone_has_no_tempo(self, tmp_path):
        """自己相関は lag 0 で割るので、正弦波のわずかな揺れでも山が 0.97 になる（実測）。床で落とす。"""
        result = audio.analyze_file(_write(tmp_path / "tone.wav", _sine(997, 12.0)), features=["tempo"])
        assert "tempo" not in result
        assert "立ち上がり" in result["skipped"][0]["reason"]

    def test_too_short_is_skipped(self, tmp_path):
        result = audio.analyze_file(_write(tmp_path / "short.wav", _clicks(120, 3.0)))
        assert "tempo" not in result
        assert [s["measure"] for s in result["skipped"]] == ["tempo"]
        assert "短すぎます" in result["skipped"][0]["reason"]


class TestKeyFromAudio:
    def test_c_major_progression(self, tmp_path):
        x = _progression([(48, [60, 64, 67]), (53, [65, 69, 72]), (55, [67, 71, 74]), (48, [60, 64, 67])])
        key = audio.analyze_file(_write(tmp_path / "c.wav", x), features=["key"])["key"]
        assert key["candidates"][0]["key"] == "C major"
        assert key["method"] == "chroma"

    def test_a_minor_progression(self, tmp_path):
        x = _progression([(57, [69, 72, 76]), (50, [62, 65, 69]), (52, [64, 68, 71]), (57, [69, 72, 76])])
        key = audio.analyze_file(_write(tmp_path / "am.wav", x), features=["key"])["key"]
        assert key["candidates"][0]["key"] == "A minor"


class TestReading:
    def test_block_boundaries_do_not_change_the_result(self, tmp_path, monkeypatch):
        """30 秒ずつ読んでもフレームが途切れないこと。1 秒ずつ読んで比べる。"""
        x = _drums(120, 12.0, [(0, "k"), (8, "k"), (4, "s"), (12, "s")]) + _sine(440, 12.0, 0.1)
        path = _write(tmp_path / "d.wav", x)
        whole = audio.analyze_file(path)
        monkeypatch.setattr(audio, "BLOCK_SECONDS", 1)
        chunked = audio.analyze_file(path)
        assert chunked["spectrum"] == whole["spectrum"]
        assert chunked["tempo"] == whole["tempo"]
        assert chunked["key"] == whole["key"]

    def test_range_reads_only_that_part(self, tmp_path):
        x = np.concatenate([_sine(80, 5.0), _sine(1000, 5.0)])
        path = _write(tmp_path / "two.wav", x, channels=1)
        first = audio.analyze_file(path, stop=5.0, features=["spectrum"])
        second = audio.analyze_file(path, start=5.0, features=["spectrum"])
        assert first["seconds"] == pytest.approx(5.0)
        assert first["spectrum"]["bands_db"]["low"] == pytest.approx(0.0, abs=0.2)
        assert second["spectrum"]["bands_db"]["mid"] == pytest.approx(0.0, abs=0.2)

    def test_mono_and_stereo_agree(self, tmp_path):
        x = _pink(5.0)
        mono = audio.analyze_file(_write(tmp_path / "m.wav", x, channels=1), features=["spectrum"])
        stereo = audio.analyze_file(_write(tmp_path / "s.wav", x, channels=2), features=["spectrum"])
        assert mono["spectrum"] == stereo["spectrum"]

    def test_silence_skips_everything(self, tmp_path):
        path = _write(tmp_path / "silence.wav", np.zeros(SR * 10, dtype=np.float32))
        result = audio.analyze_file(path)
        assert {"spectrum", "tempo", "key"}.isdisjoint(result)
        assert [s["measure"] for s in result["skipped"]] == ["spectrum", "tempo", "key"]

    def test_unreadable_format_says_what_to_do(self, tmp_path):
        """m4a は soundfile で読めない。変換を案内する。"""
        path = tmp_path / "song.m4a"
        path.write_bytes(b"\x00\x00\x00\x20ftypM4A " + b"\x00" * 64)
        with pytest.raises(audio.AudioReadError, match="wav か flac に変換"):
            audio.analyze_file(str(path))

    def test_unknown_feature_is_refused(self, tmp_path):
        path = _write(tmp_path / "s.wav", _sine(440, 1.0), channels=1)
        with pytest.raises(ValueError, match="知らない項目"):
            audio.analyze_file(path, features=["loudness"])
