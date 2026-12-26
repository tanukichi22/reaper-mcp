"""音声ファイルから帯域・テンポ・キーを出す。numpy と soundfile だけ。

**STFT は 2 種類取る**（実測で決めた）。

| 窓 | 使い道 | 理由 |
|---|---|---|
| 8192 / hop 4096 | 帯域・クロマ | 44.1 kHz で 1 ビン 5.4 Hz。低音の半音（C3 付近で約 8 Hz）を分けられる |
| 1024 / hop 512 | 立ち上がり（spectral flux） | 11.6 ms 刻み。テンポの時間分解能 |

ファイルは ``soundfile`` で 30 秒ずつ読み、曲を丸ごとメモリに載せない。
5 分・44.1 kHz・ステレオで約 5 秒・200 MB 未満。MCP サーバのプロセスで動くので REAPER は止まらない。
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from typing import Any

import numpy as np
import soundfile as sf

from .key import estimate_key
from .result import confidence_level
from .tempo import tempo_estimate

__all__ = [
    "BANDS",
    "FEATURES",
    "AudioReadError",
    "analyze_file",
    "band_balance",
    "spectral_tilt",
]

FEATURES = ("spectrum", "tempo", "key")

#: 帯域の区切り。「低域が多い」「こもっている」「刺さる」を言葉にする粒度。
BANDS: tuple[tuple[str, float, float], ...] = (
    ("sub", 20.0, 60.0),
    ("low", 60.0, 250.0),
    ("low_mid", 250.0, 500.0),
    ("mid", 500.0, 2000.0),
    ("high_mid", 2000.0, 4000.0),
    ("presence", 4000.0, 6000.0),
    ("air", 6000.0, 20000.0),
)

LONG_N, LONG_HOP = 8192, 4096
SHORT_N, SHORT_HOP = 1024, 512
BLOCK_SECONDS = 30

#: 帯域の値の下限（その帯域に何も無いとき）。JSON に -inf は書けない。
FLOOR_DB = -120.0

#: クロマに畳む範囲。下は C2（これより下はビンが半音より粗い）、上は倍音が主になる手前。
CHROMA_FMIN, CHROMA_FMAX = 65.0, 5000.0

#: テンポを探す範囲と、120 BPM を中心にした重み（対数正規、σ = 1 オクターブ）。
TEMPO_MIN, TEMPO_MAX = 60.0, 200.0
TEMPO_CENTER, TEMPO_SIGMA_OCT = 120.0, 1.0
#: 2 拍分の周期を足す割合。2/3 の取り違え（hiphop・waltz）が減った。
TEMPO_TWO_BEATS = 0.5
#: 立ち上がりの帯域と重み。ハイハットの高域を軽くする。
ONSET_BANDS: tuple[tuple[float, float, float], ...] = (
    (0.0, 200.0, 1.0),
    (200.0, 5000.0, 1.0),
    (5000.0, 1.0e9, 0.5),
)
#: 立ち上がりの強さの平均（dB / ビン / フレーム）がこれ未満なら「テンポが無い」。
#: 自己相関は lag 0 で割るので、持続する正弦波のわずかな揺れ（平均 0.06）でも山が 0.97 になる。
#: 実測: 正弦波 0.003〜0.06、三和音の進行 1.4、ピンクノイズ 10、ドラム 8〜11。
ONSET_FLOOR = 0.5
#: 立ち上がりを見るときの、フレームごとのダイナミックレンジ（dB）。
ONSET_RANGE_DB = 60.0
#: 自己相関の山の強さ（lag 0 で割った値）の目安。
#: 試作ではクリック 0.83、ピンクノイズ 0.01。合成信号からの暫定値で、実曲で見直す。
TEMPO_HIGH, TEMPO_MID = 0.35, 0.15

#: 項目ごとに要る長さ（秒）。これより短い区間は、推定しても数字が意味を持たない。
MIN_SECONDS = {"spectrum": LONG_N / 22050.0, "key": 2.0, "tempo": 8.0}


class AudioReadError(ValueError):
    """soundfile が読めなかった（m4a / aac など）。"""


# --------------------------------------------------------------------------
# 少しずつ読む
# --------------------------------------------------------------------------


class _Framer:
    """流れてくるサンプルを、窓 ``n``・hop ``hop`` のフレームに切る。ブロックの境目でも途切れない。"""

    def __init__(self, n: int, hop: int) -> None:
        self.n, self.hop = n, hop
        self.buf = np.zeros(0, dtype=np.float32)

    def push(self, samples: np.ndarray) -> np.ndarray | None:
        buf = np.concatenate([self.buf, samples]) if self.buf.size else samples
        if buf.size < self.n:
            self.buf = buf
            return None
        count = 1 + (buf.size - self.n) // self.hop
        frames = np.lib.stride_tricks.sliding_window_view(buf, self.n)[:: self.hop][:count]
        self.buf = buf[count * self.hop :].copy()
        return frames


def _blocks(path: str, start: float, stop: float | None) -> tuple[int, int, Iterable[np.ndarray]]:
    """(サンプルレート, チャンネル数, L+R のブロック列)。"""
    try:
        f = sf.SoundFile(path)
    except (sf.LibsndfileError, RuntimeError) as exc:
        raise AudioReadError(
            f"{path} を読めません（{exc}）。wav / flac / ogg / mp3 以外（m4a / aac など）は"
            "スペクトル・BPM・キーを測れないので、wav か flac に変換してから渡してください"
        ) from None

    sr, channels = f.samplerate, f.channels
    first = max(0, int(round(start * sr)))
    last = f.frames if stop is None else min(f.frames, int(round(stop * sr)))

    def gen() -> Iterable[np.ndarray]:
        with f:
            if first > 0:
                f.seek(first)
            remaining = last - first
            while remaining > 0:
                block = f.read(min(remaining, BLOCK_SECONDS * sr), dtype="float32", always_2d=True)
                if not len(block):
                    break
                remaining -= len(block)
                yield block.sum(axis=1, dtype=np.float32)

    return sr, channels, gen()


# --------------------------------------------------------------------------
# 集計
# --------------------------------------------------------------------------


class _LongStats:
    """長い窓: パワーの時間平均（帯域）と、振幅を 12 半音に畳んだものの合計（クロマ）。"""

    def __init__(self, sr: int) -> None:
        self.window = np.hanning(LONG_N).astype(np.float32)
        self.freqs = np.fft.rfftfreq(LONG_N, 1.0 / sr)
        self.power = np.zeros(self.freqs.size)
        self.frames = 0
        mask = (self.freqs >= CHROMA_FMIN) & (self.freqs <= min(CHROMA_FMAX, sr / 2))
        self.chroma_bins = np.nonzero(mask)[0]
        pcs = (np.rint(12 * np.log2(self.freqs[mask] / 440.0)).astype(int) + 9) % 12
        self.fold = np.zeros((12, self.chroma_bins.size))
        self.fold[pcs, np.arange(self.chroma_bins.size)] = 1.0
        self.chroma = np.zeros(12)

    def add(self, frames: np.ndarray) -> None:
        mag = np.abs(np.fft.rfft(frames * self.window, axis=1))
        self.power += (mag * mag).sum(axis=0)
        self.frames += len(frames)
        self.chroma += self.fold @ mag[:, self.chroma_bins].sum(axis=0)


class _Onsets:
    """短い窓: 帯域別の対数振幅の増分（spectral flux）を重み付きで足した、立ち上がりの強さ。"""

    def __init__(self, sr: int) -> None:
        self.window = np.hanning(SHORT_N).astype(np.float32)
        freqs = np.fft.rfftfreq(SHORT_N, 1.0 / sr)
        self.bands = [
            (np.nonzero((freqs >= lo) & (freqs < hi) & (freqs > 0))[0], weight)
            for lo, hi, weight in ONSET_BANDS
        ]
        self.bands = [(bins, w) for bins, w in self.bands if bins.size]
        self.prev: np.ndarray | None = None
        self.env: list[np.ndarray] = []

    def add(self, frames: np.ndarray) -> None:
        mag = np.abs(np.fft.rfft(frames * self.window, axis=1))
        logmag = 20.0 * np.log10(np.maximum(mag, 1e-3))
        # フレームの最大から ONSET_RANGE_DB 下で切る。持続する正弦波でも、正と負の周波数の漏れが
        # 干渉して遠いビンの振幅が周期的に揺れ、それが「テンポ」に見える（実測: 997 Hz で high が付いた）
        logmag = np.maximum(logmag, logmag.max(axis=1, keepdims=True) - ONSET_RANGE_DB)
        stacked = logmag if self.prev is None else np.vstack([self.prev[None, :], logmag])
        self.prev = logmag[-1]
        flux = np.maximum(np.diff(stacked, axis=0), 0.0)
        if self.env == [] and flux.shape[0] < logmag.shape[0]:
            flux = np.vstack([np.zeros((1, flux.shape[1])), flux])  # 先頭フレームは増分 0
        onset = np.zeros(flux.shape[0])
        for bins, weight in self.bands:
            onset += weight * flux[:, bins].mean(axis=1)
        self.env.append(onset)

    def envelope(self) -> np.ndarray:
        return np.concatenate(self.env) if self.env else np.zeros(0)


# --------------------------------------------------------------------------
# 数字にする
# --------------------------------------------------------------------------


def _db(ratio: float) -> float:
    if not ratio > 0:
        return FLOOR_DB
    # + 0.0 で -0.0 を 0.0 にする（1 帯域だけ鳴っていると round が -0.0 を返し、JSON に "-0.0" と出る）
    return max(FLOOR_DB, round(10.0 * math.log10(ratio), 1)) + 0.0


def band_balance(freqs: np.ndarray, power: np.ndarray) -> dict[str, float] | None:
    """全帯域の合計を 0 dB としたときの各帯域。何も鳴っていなければ None。

    **全体比にするのは、音量差が帯域差に化けないため。** 比べるときに `bands_db` の差が
    そのまま「バランスの差」になる。
    """
    energies = {
        name: float(power[(freqs >= lo) & (freqs < hi)].sum()) for name, lo, hi in BANDS
    }
    total = sum(energies.values())
    if not total > 0:
        return None
    return {name: _db(e / total) for name, e in energies.items()}


def spectral_tilt(freqs: np.ndarray, power: np.ndarray) -> float | None:
    """1/3 オクターブごとの平均パワー密度に直線を当てた傾き（dB/oct）。明るい / 暗いの目安。

    ビン単位の回帰にすると、ビンの数が多い高域が傾きを決めてしまう。
    ピンクノイズで -3 dB/oct になる（試作で -3.01）。
    """
    xs, ys = [], []
    nyquist = freqs[-1]
    for k in range(-15, 13):  # 31.5 Hz 〜 16 kHz
        center = 1000.0 * 2.0 ** (k / 3.0)
        lo, hi = center * 2.0 ** (-1 / 6), center * 2.0 ** (1 / 6)
        if hi > nyquist:
            break
        band = power[(freqs >= lo) & (freqs < hi)]
        if band.size and band.mean() > 0:
            xs.append(math.log2(center / 1000.0))
            ys.append(10.0 * math.log10(float(band.mean())))
    if len(xs) < 3:
        return None
    slope = float(np.polyfit(xs, ys, 1)[0])
    return round(slope, 2)


def _tempo(env: np.ndarray, fps: float) -> dict[str, Any] | None:
    """立ち上がりの強さの自己相関から、1 位のテンポを倍・半分の組にして返す。"""
    if env.size < 8 or env.mean() < ONSET_FLOOR:
        return None
    x = env - env.mean()
    size = 1 << int(math.ceil(math.log2(2 * x.size)))
    spec = np.fft.rfft(x, n=size)
    ac = np.fft.irfft(np.abs(spec) ** 2, n=size)[: x.size]
    if not ac[0] > 0:
        return None
    ac = ac / ac[0]

    lag_min = max(1, int(math.floor(60.0 * fps / TEMPO_MAX)))
    lag_max = int(math.ceil(60.0 * fps / TEMPO_MIN))
    if 2 * lag_max + 1 >= ac.size:
        return None
    lags = np.arange(lag_min, lag_max + 1)
    bpms = 60.0 * fps / lags
    weight = np.exp(-0.5 * (np.log2(bpms / TEMPO_CENTER) / TEMPO_SIGMA_OCT) ** 2)
    score = (ac[lags] + TEMPO_TWO_BEATS * ac[2 * lags]) * weight
    best = int(lags[int(np.argmax(score))])

    # 山の頂点を放物線で補間する（lag 1 つが 128 BPM 付近で約 3 BPM に当たる）
    y0, y1, y2 = ac[best - 1], ac[best], ac[best + 1]
    denom = y0 - 2 * y1 + y2
    shift = 0.5 * (y0 - y2) / denom if denom < 0 else 0.0
    bpm = 60.0 * fps / (best + max(-0.5, min(0.5, shift)))

    strength = float(max(0.0, y1))
    return tempo_estimate(bpm, confidence=confidence_level(strength, high=TEMPO_HIGH, mid=TEMPO_MID))


def analyze_file(
    path: str,
    *,
    start: float = 0.0,
    stop: float | None = None,
    features: Iterable[str] = FEATURES,
) -> dict[str, Any]:
    """``path`` の [start, stop) 秒を読み、``features`` を測る。

    返り値は ``{"spectrum": ..., "tempo": ..., "key": ..., "skipped": [{"measure", "reason"}]}``。
    測れなかった項目は**黙って欠けさせず** ``skipped`` に理由を入れる。
    読めないファイルは ``AudioReadError``。
    """
    want = [f for f in FEATURES if f in set(features)]
    unknown = set(features) - set(FEATURES)
    if unknown:
        raise ValueError(f"知らない項目です: {', '.join(sorted(unknown))}（{' / '.join(FEATURES)}）")

    sr, _channels, blocks = _blocks(path, start, stop)
    long = _LongStats(sr) if ("spectrum" in want or "key" in want) else None
    onsets = _Onsets(sr) if "tempo" in want else None
    long_framer = _Framer(LONG_N, LONG_HOP)
    short_framer = _Framer(SHORT_N, SHORT_HOP)

    samples = 0
    for block in blocks:
        samples += block.size
        if long is not None:
            frames = long_framer.push(block)
            if frames is not None:
                long.add(frames)
        if onsets is not None:
            frames = short_framer.push(block)
            if frames is not None:
                onsets.add(frames)

    seconds = samples / sr
    out: dict[str, Any] = {}
    skipped: list[dict[str, str]] = []

    def skip(name: str, reason: str) -> None:
        skipped.append({"measure": name, "reason": reason})

    for name in want:
        need = MIN_SECONDS[name]
        if seconds < need:
            skip(name, f"区間が短すぎます（{seconds:.1f} 秒。{name} には {need:.1f} 秒以上要ります）")
            continue

        if name == "spectrum":
            assert long is not None
            bands = band_balance(long.freqs, long.power) if long.frames else None
            if bands is None:
                skip(name, "音が入っていません（無音）")
                continue
            out["spectrum"] = {
                "bands_db": bands,
                "tilt_db_per_oct": spectral_tilt(long.freqs, long.power / long.frames),
            }
        elif name == "key":
            assert long is not None
            key = estimate_key(long.chroma.tolist(), method="chroma") if long.frames else None
            if key is None:
                skip(name, "音程のある音が入っていません")
                continue
            out["key"] = key
        elif name == "tempo":
            assert onsets is not None
            tempo = _tempo(onsets.envelope(), sr / SHORT_HOP)
            if tempo is None:
                skip(name, "はっきりした立ち上がりがありません（持続音だけか、無音です）")
                continue
            out["tempo"] = tempo

    out["seconds"] = round(seconds, 3)
    out["samplerate"] = sr
    out["skipped"] = skipped
    return out
