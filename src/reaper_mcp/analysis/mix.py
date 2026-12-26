"""MIX 用のファイル解析。左右のパワーを平均し、ピークは大きい側を採る。"""
from __future__ import annotations

import math
from contextlib import contextmanager

import numpy as np
import soundfile as sf

BANDS = (
    ("sub", 20, 60), ("low", 60, 250), ("low_mid", 250, 500),
    ("mid", 500, 2000), ("high_mid", 2000, 4000),
    ("presence", 4000, 6000), ("air", 6000, 20000),
)
LIMIT = 100
POWER_FLOOR = 1e-12  # -120 dBFS


def _db(power):
    return round(10 * math.log10(max(float(power), POWER_FLOOR)), 2)


@contextmanager
def _audio(path, start, stop):
    try:
        with sf.SoundFile(path) as f:
            if f.channels not in (1, 2):
                raise ValueError("モノまたはステレオのステムを渡してください")
            sr = f.samplerate
            first = round(start * sr)
            last = f.frames if stop is None else min(f.frames, round(stop * sr))
            if first < 0 or first >= last:
                raise ValueError("解析区間が空か範囲外です")
            f.seek(first)
            yield f, last - first
    except (sf.LibsndfileError, OSError) as exc:
        raise ValueError(f"音声ファイルを読めません: {exc}") from None


def _blocks(f, size, length):
    for x in f.blocks(blocksize=size, frames=length, always_2d=True):
        if not np.isfinite(x).all():
            raise ValueError("音声に NaN または無限大が含まれています")
        yield x


def _metadata(f, n):
    return dict(samplerate=f.samplerate, channels=f.channels, seconds=n / f.samplerate)


def dynamics_stats(sr, blocks):
    peak = power = 0.0
    low, high, count = math.inf, -math.inf, 0
    for x in blocks:
        peak = max(peak, float(np.abs(x).max()))
        energy = float(np.sum(x * x))
        power += energy
        count += x.size
        db = _db(energy / x.size)
        low, high = min(low, db), max(high, db)
    rms = power / max(count, 1)
    return dict(peak_dbfs=_db(peak**2), rms_dbfs=_db(rms),
                crest_factor_db=_db(peak**2 / rms) if rms else None,
                dynamic_spread_db=round(high - low, 2) if count else 0,
                silent=rms <= POWER_FLOOR)


def analyze_dynamics(path, *, start=0, stop=None):
    with _audio(path, start, stop) as (f, n):
        sr = f.samplerate
        return dict(**_metadata(f, n), dynamics=dynamics_stats(sr, _blocks(f, sr, n)))


def analyze_stereo(path, *, start=0, stop=None):
    with _audio(path, start, stop) as (f, n):
        ll = rr = lr = 0.0
        for x in _blocks(f, f.samplerate, n):
            l, r = x[:, 0], x[:, -1]
            ll += float(np.sum(l*l))
            rr += float(np.sum(r*r))
            lr += float(np.sum(l*r))
        corr = max(-1., min(1., lr / math.sqrt(ll*rr))) if ll*rr else None
        mid = max(0., (ll+rr+2*lr)/(4*n))
        side = max(0., (ll+rr-2*lr)/(4*n))
        stats = dict(correlation=corr, mid_db=_db(mid), side_db=_db(side),
                     width_ratio=side/(mid+side) if mid+side else None,
                     mono_compatibility=mid/(mid+side) if mid+side else None)
        return dict(**_metadata(f, n), stereo=stats)


def _spectra(f, n):
    """100 ms ごとに Hann 窓のエネルギーと片側 FFT の倍率を補正した平均二乗値。"""
    size = max(4, round(f.samplerate / 10))
    freq = np.fft.rfftfreq(size, 1/f.samplerate)
    edges = [(freq.searchsorted(lo), freq.searchsorted(hi)) for _, lo, hi in BANDS]
    hann = np.hanning(size)
    for x in _blocks(f, size, n):
        w = hann if len(x) == size else np.ones(len(x))
        energy = np.abs(np.fft.rfft(x*w[:, None], n=size, axis=0))**2
        power = energy.mean(axis=1) * (2 / (size * np.sum(w*w)))
        if size % 2 == 0:
            power[-1] *= 0.5
        yield np.array([power[a:b].sum() for a, b in edges])


def analyze_track(path, *, start=0, stop=None):
    with _audio(path, start, stop) as (f, n):
        total = np.zeros(len(BANDS))
        low = np.full(len(BANDS), np.inf)
        high = total.copy()
        for count, p in enumerate(_spectra(f, n), 1):
            total += p
            low = np.minimum(low, p)
            high = np.maximum(high, p)
        bands = [dict(band=name, mean_db=_db(total[i]/count),
                      min_db=_db(low[i]), peak_db=_db(high[i]))
                 for i, (name, _, _) in enumerate(BANDS)]
    return dict(**analyze_dynamics(path, start=start, stop=stop), band_dynamics=dict(bands=bands))


def analyze_masking(path_a, path_b, *, start=0, stop=None, threshold_db=45.0):
    if not 0 <= threshold_db <= 120:
        raise ValueError("threshold_db は 0〜120")
    with _audio(path_a, start, stop) as (a, na), _audio(path_b, start, stop) as (b, nb):
        if a.samplerate != b.samplerate:
            raise ValueError("同じサンプルレートのステムを渡してください")
        sr, n = a.samplerate, min(na, nb)
        step = max(4, round(sr / 10))
        floor = 10**(-threshold_db/10)
        overlap, count = [], 0
        hits = dict.fromkeys([name for name, _, _ in BANDS], 0)
        for i, (x, y) in enumerate(zip(_spectra(a, n), _spectra(b, n))):
            bands = []
            for j in np.flatnonzero(np.minimum(x, y) >= floor):
                name = BANDS[j][0]
                hits[name] += 1
                bands.append(dict(band=name, a_db=_db(x[j]), b_db=_db(y[j])))
            if bands:
                count += 1
                if count <= LIMIT:
                    overlap.append(dict(start=start+i*step/sr, end=start+min(n,(i+1)*step)/sr,
                                        overlapping_bands=bands))
        return dict(overlap=overlap, count=count, truncated=count>LIMIT, band_counts=hits,
                    threshold_db=threshold_db, seconds=n/sr, samplerate=sr,
                    channels_a=a.channels, channels_b=b.channels)


def detect_clipping(path, *, start=0, stop=None, threshold=0.999, min_run=1):
    if not 0 < threshold <= 1 or min_run < 1:
        raise ValueError("threshold は (0,1]、min_run は 1 以上")
    with _audio(path, start, stop) as (f, n):
        sr = f.samplerate
        pos = round(start*sr)
        regions = []
        count = total = run = 0
        peak = 0.
        for x in _blocks(f, sr, n):
            level = np.max(np.abs(x), axis=1)
            hit = level >= threshold
            edges = np.flatnonzero(np.diff(hit, prepend=bool(run), append=False))
            at = 0
            for end in edges:
                if run or (end > at and hit[at]):
                    run += int(end-at)
                    peak = max(peak, float(level[at:end].max(initial=0)))
                    if end == len(hit) and pos+end < round(start*sr)+n:
                        break
                    if run >= min_run:
                        total += run
                        count += 1
                        if count <= LIMIT:
                            regions.append(dict(start=float(pos+end-run)/sr, end=float(pos+end)/sr,
                                                samples=run, peak=peak))
                    run, peak = 0, 0.
                at = end
            pos += len(hit)
        return dict(**_metadata(f, n), threshold=threshold, count=count, total_samples=total,
                    total_seconds=total/sr, regions=regions, truncated=count>LIMIT)
