"""ミックス優先 S の解析（docs/MIX-ANALYSIS.md）のテスト。REAPER 不要。

``analysis/mix.py`` は純粋な計算（numpy で合成した信号を wav に書いて読む）なので、
ここで数を縛る。守るのは「逆相なら相関 -1・モノラル互換 0」「モノラルは相関 1・幅 0」
「無音は silent」「フルスケールはクリップ」「同じ周波数どうしはマスク、離せば 0」。

numpy / soundfile が無ければ skip（``analysis/audio.py`` のテストと同じ方針）。
"""

from __future__ import annotations

import pytest

np = pytest.importorskip("numpy", reason="[analysis]（numpy）が無い")
sf = pytest.importorskip("soundfile", reason="[analysis]（soundfile）が無い")

from reaper_mcp.analysis.mix import (
    BANDS,
    analyze_dynamics,
    analyze_masking,
    analyze_stereo,
    analyze_track,
    detect_clipping,
    dynamics_stats,
)

SR = 44100



def _write(tmp_path, name, data, *, channels=2):
    x = np.stack([data] * channels, axis=1) if channels > 1 else data
    path = tmp_path / name
    sf.write(path, x, SR)
    return str(path)


def _sine(freq, seconds, amp=0.3):
    t = np.arange(int(seconds * SR)) / SR
    return (amp * np.sin(2 * np.pi * freq * t)).astype(np.float32)


# ------------------------------------------------------------------- 帯域（analyze_track）


class TestTrackBands:
    @pytest.mark.parametrize(
        ("freq", "band"),
        [(40, "sub"), (80, "low"), (350, "low_mid"), (1000, "mid"),
         (3000, "high_mid"), (5000, "presence"), (9000, "air")],
    )
    def test_a_sine_lands_in_its_band(self, tmp_path, freq, band):
        path = _write(tmp_path, "s.wav", _sine(freq, 2.0), channels=1)
        bands = analyze_track(path)["band_dynamics"]["bands"]
        by_name = {b["band"]: b for b in bands}
        assert list(by_name) == [n for n, _, _ in BANDS]
        # その帯域が他より明確に大きい
        peak = by_name[band]["peak_db"]
        assert all(by_name[n]["peak_db"] < peak - 10 for n, _, _ in BANDS if n != band)

    def test_stereo_is_l_power(self, tmp_path):
        """ステレオは L+R のパワー。同じ音を 2ch にしても帯域はほぼ同じ。"""
        x = _sine(440, 2.0)
        mono = analyze_track(_write(tmp_path, "m.wav", x, channels=1))["band_dynamics"]["bands"]
        stereo = analyze_track(_write(tmp_path, "s.wav", x, channels=2))["band_dynamics"]["bands"]
        for a, b in zip(mono, stereo):
            assert a["band"] == b["band"]
            assert a["peak_db"] == pytest.approx(b["peak_db"], abs=0.5)


# --------------------------------------------------------------- ステレオ（analyze_stereo）


class TestStereo:
    def test_antiphase_cancels_in_mono(self, tmp_path):
        t = np.arange(SR * 2) / SR
        l = (0.3 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
        r = (-l).astype(np.float32)
        path = tmp_path / "anti.wav"
        sf.write(path, np.stack([l, r], axis=1), SR)
        s = analyze_stereo(str(path))["stereo"]
        assert s["correlation"] == pytest.approx(-1.0, abs=0.01)
        assert s["mono_compatibility"] == pytest.approx(0.0, abs=0.01)
        assert s["width_ratio"] == pytest.approx(1.0, abs=0.01)

    def test_mono_is_correlated_and_narrow(self, tmp_path):
        path = _write(tmp_path, "m.wav", _sine(440, 2.0), channels=1)
        s = analyze_stereo(path)["stereo"]
        assert s["correlation"] == pytest.approx(1.0, abs=0.001)
        assert s["width_ratio"] == pytest.approx(0.0, abs=0.001)
        assert s["mono_compatibility"] == pytest.approx(1.0, abs=0.001)



# --------------------------------------------------------------- ダイナミクス


class TestDynamics:
    def test_silence_is_silent(self, tmp_path):
        path = _write(tmp_path, "sil.wav", np.zeros(SR * 2, dtype=np.float32), channels=1)
        d = analyze_dynamics(path)["dynamics"]
        assert d["silent"] is True
        assert d["rms_dbfs"] <= -120.0

    def test_peak_and_rms_of_a_full_scale_sine(self, tmp_path):
        x = (np.sin(2 * np.pi * 997 * np.arange(SR) / SR)).astype(np.float32)
        path = _write(tmp_path, "s.wav", x, channels=1)
        d = analyze_dynamics(path)["dynamics"]
        assert d["peak_dbfs"] == pytest.approx(0.0, abs=0.1)
        # フルスケール正弦の RMS は 1/sqrt(2) → -3.01 dBFS
        assert d["rms_dbfs"] == pytest.approx(-3.01, abs=0.1)

    def test_dynamics_stats_handles_empty(self):
        d = dynamics_stats(SR, [])
        assert d["silent"] is True


# --------------------------------------------------------------- クリッピング


class TestClipping:
    def test_full_scale_sine_is_clipped(self, tmp_path):
        x = np.clip(np.sin(2 * np.pi * 440 * np.arange(SR * 2) / SR) * 2, -1, 1).astype(np.float32)
        path = _write(tmp_path, "clip.wav", x, channels=1)
        r = detect_clipping(path)
        assert r["count"] >= 1
        assert r["total_samples"] > SR  # 1 秒ぶん以上は張り付いている

    def test_quiet_sine_has_no_clipping(self, tmp_path):
        path = _write(tmp_path, "q.wav", _sine(440, 1.0, amp=0.3), channels=1)
        r = detect_clipping(path)
        assert r["count"] == 0
        assert r["total_samples"] == 0

    def test_regions_are_time_ranges(self, tmp_path):
        x = np.zeros(SR, dtype=np.float32)
        x[1000:1100] = 1.0  # 1.0 に張り付く 100 サンプル
        path = _write(tmp_path, "r.wav", x, channels=1)
        regions = detect_clipping(path, threshold=0.999)["regions"]
        assert regions and regions[0]["samples"] == 100
        assert regions[0]["start"] == pytest.approx(1000 / SR, abs=0.001)

    def test_min_run_filters_short_runs(self, tmp_path):
        x = np.zeros(SR, dtype=np.float32)
        x[100] = 1.0
        x[1000] = 1.0
        path = _write(tmp_path, "m.wav", x, channels=1)
        assert detect_clipping(path, min_run=1)["count"] == 2
        assert detect_clipping(path, min_run=2)["count"] == 0


    def test_bad_threshold_is_refused(self, tmp_path):
        path = _write(tmp_path, "s.wav", _sine(440, 1.0), channels=1)
        with pytest.raises(ValueError, match="threshold"):
            detect_clipping(path, threshold=0.0)


# --------------------------------------------------------------- マスキング


class TestMasking:
    def test_same_frequency_overlaps(self, tmp_path):
        a = _write(tmp_path, "a.wav", _sine(100, 2.0), channels=1)
        b = _write(tmp_path, "b.wav", _sine(100, 2.0), channels=1)
        out = analyze_masking(a, b)
        assert out["samplerate"] == SR
        assert out["channels_a"] == out["channels_b"] == 1
        assert len(out["overlap"]) > 0
        bands = {r["band"] for row in out["overlap"] for r in row["overlapping_bands"]}
        assert "low" in bands  # 100 Hz は low 帯

    def test_separated_frequencies_do_not_overlap(self, tmp_path):
        a = _write(tmp_path, "a.wav", _sine(100, 2.0), channels=1)
        b = _write(tmp_path, "b.wav", _sine(4000, 2.0), channels=1)
        out = analyze_masking(a, b)
        assert out["overlap"] == []

    def test_threshold_controls_sensitivity(self, tmp_path):
        a = _write(tmp_path, "a.wav", _sine(100, 2.0, amp=0.1), channels=1)
        b = _write(tmp_path, "b.wav", _sine(100, 2.0, amp=0.1), channels=1)
        lo = len(analyze_masking(a, b, threshold_db=3.0)["overlap"])
        hi = len(analyze_masking(a, b, threshold_db=60.0)["overlap"])
        assert hi > lo

    def test_silence_has_no_overlap(self, tmp_path):
        a = _write(tmp_path, "a.wav", _sine(100, 2.0), channels=1)
        b = _write(tmp_path, "s.wav", np.zeros(SR * 2, dtype=np.float32), channels=1)
        assert analyze_masking(a, b)["overlap"] == []

def test_channel_peaks_and_block_boundary(tmp_path):
    path = tmp_path / "lr.wav"
    x = np.zeros((SR*2, 2))
    x[SR-3:SR+4] = [1, -1]
    x[-1, 0] = 1
    sf.write(path, x, SR)
    assert analyze_track(path)["dynamics"]["peak_dbfs"] == pytest.approx(0, abs=.01)
    result = detect_clipping(path)
    assert result["total_samples"] == 8
    assert [r["samples"] for r in result["regions"]] == [7, 1]
    assert detect_clipping(path, start=1)["regions"][0]["start"] == 1


def test_non_simultaneous(tmp_path):
    tone = _sine(100, 1)
    a = _write(tmp_path, "a.wav", np.r_[tone, np.zeros(SR)])
    b = _write(tmp_path, "b.wav", np.r_[np.zeros(SR), tone])
    assert analyze_masking(a, b)["count"] == 0


def test_item_window(tmp_path, monkeypatch):
    from reaper_mcp.ops import mix
    path = _write(tmp_path, "source.wav", np.r_[np.ones(SR), np.zeros(SR)])
    row = dict(file=path, length=2, offset=1, item_length=1)
    monkeypatch.setattr(mix, "_resolve", lambda tr, specs: [row])
    result = mix.analyze_track(None, "{12345678-1234-1234-1234-123456789ABC}")
    assert result["dynamics"]["silent"]
    assert result["seconds"] == 1

def test_partial_fft_normalization(tmp_path):
    path = _write(tmp_path, "short.wav", _sine(1000, 0.05), channels=1)
    out = analyze_track(path)
    mid = next(b for b in out["band_dynamics"]["bands"] if b["band"] == "mid")
    assert mid["mean_db"] == pytest.approx(out["dynamics"]["rms_dbfs"], abs=0.1)
