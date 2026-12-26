"""RMVPE の推論。

RVC-Project/Retrieval-based-Voice-Conversion-WebUI の ``infer/rmvpe.py``（MIT）から
推論に要る部分だけ。``tools.cuda_graph`` と ``configs.config`` は使わない。
論文のコード（Dream-High/RMVPE）は Apache-2.0。重み ``rmvpe.pt`` は RVC の MIT 配布。
"""

from __future__ import annotations

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from librosa.filters import mel as librosa_mel

__all__ = ["RMVPE"]


class BiGRU(nn.Module):
    def __init__(self, input_features: int, hidden_features: int, num_layers: int) -> None:
        super().__init__()
        self.gru = nn.GRU(
            input_features, hidden_features, num_layers=num_layers, batch_first=True, bidirectional=True
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.gru(x)[0]


class ConvBlockRes(nn.Module):
    def __init__(self, in_channels: int, out_channels: int, momentum: float = 0.01) -> None:
        super().__init__()
        self.conv = nn.Sequential(
            nn.Conv2d(in_channels, out_channels, 3, padding=1, bias=False),
            nn.BatchNorm2d(out_channels, momentum=momentum),
            nn.ReLU(),
            nn.Conv2d(out_channels, out_channels, 3, padding=1, bias=False),
            nn.BatchNorm2d(out_channels, momentum=momentum),
            nn.ReLU(),
        )
        if in_channels != out_channels:
            self.shortcut = nn.Conv2d(in_channels, out_channels, 1)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        if not hasattr(self, "shortcut"):
            return self.conv(x) + x
        return self.conv(x) + self.shortcut(x)


class ResEncoderBlock(nn.Module):
    def __init__(
        self, in_channels: int, out_channels: int, kernel_size, n_blocks: int = 1, momentum: float = 0.01
    ) -> None:
        super().__init__()
        self.n_blocks = n_blocks
        self.conv = nn.ModuleList()
        self.conv.append(ConvBlockRes(in_channels, out_channels, momentum))
        for _ in range(n_blocks - 1):
            self.conv.append(ConvBlockRes(out_channels, out_channels, momentum))
        self.kernel_size = kernel_size
        if kernel_size is not None:
            self.pool = nn.AvgPool2d(kernel_size=kernel_size)

    def forward(self, x: torch.Tensor):
        for conv in self.conv:
            x = conv(x)
        if self.kernel_size is not None:
            return x, self.pool(x)
        return x


class Encoder(nn.Module):
    def __init__(
        self,
        in_channels: int,
        in_size: int,
        n_encoders: int,
        kernel_size,
        n_blocks: int,
        out_channels: int = 16,
        momentum: float = 0.01,
    ) -> None:
        super().__init__()
        self.n_encoders = n_encoders
        self.bn = nn.BatchNorm2d(in_channels, momentum=momentum)
        self.layers = nn.ModuleList()
        self.latent_channels = []
        for _ in range(n_encoders):
            self.layers.append(ResEncoderBlock(in_channels, out_channels, kernel_size, n_blocks, momentum))
            self.latent_channels.append([out_channels, in_size])
            in_channels = out_channels
            out_channels *= 2
            in_size //= 2
        self.out_size = in_size
        self.out_channel = out_channels

    def forward(self, x: torch.Tensor):
        concat = []
        x = self.bn(x)
        for layer in self.layers:
            t, x = layer(x)
            concat.append(t)
        return x, concat


class Intermediate(nn.Module):
    def __init__(
        self, in_channels: int, out_channels: int, n_inters: int, n_blocks: int, momentum: float = 0.01
    ) -> None:
        super().__init__()
        self.layers = nn.ModuleList()
        self.layers.append(ResEncoderBlock(in_channels, out_channels, None, n_blocks, momentum))
        for _ in range(n_inters - 1):
            self.layers.append(ResEncoderBlock(out_channels, out_channels, None, n_blocks, momentum))

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        for layer in self.layers:
            x = layer(x)
        return x


class ResDecoderBlock(nn.Module):
    def __init__(
        self, in_channels: int, out_channels: int, stride, n_blocks: int = 1, momentum: float = 0.01
    ) -> None:
        super().__init__()
        out_padding = (0, 1) if stride == (1, 2) else (1, 1)
        self.conv1 = nn.Sequential(
            nn.ConvTranspose2d(in_channels, out_channels, 3, stride=stride, padding=1, output_padding=out_padding, bias=False),
            nn.BatchNorm2d(out_channels, momentum=momentum),
            nn.ReLU(),
        )
        self.conv2 = nn.ModuleList()
        self.conv2.append(ConvBlockRes(out_channels * 2, out_channels, momentum))
        for _ in range(n_blocks - 1):
            self.conv2.append(ConvBlockRes(out_channels, out_channels, momentum))

    def forward(self, x: torch.Tensor, concat_tensor: torch.Tensor) -> torch.Tensor:
        x = torch.cat((self.conv1(x), concat_tensor), dim=1)
        for conv in self.conv2:
            x = conv(x)
        return x


class Decoder(nn.Module):
    def __init__(self, in_channels: int, n_decoders: int, stride, n_blocks: int, momentum: float = 0.01) -> None:
        super().__init__()
        self.layers = nn.ModuleList()
        for _ in range(n_decoders):
            out_channels = in_channels // 2
            self.layers.append(ResDecoderBlock(in_channels, out_channels, stride, n_blocks, momentum))
            in_channels = out_channels

    def forward(self, x: torch.Tensor, concat_tensors: list[torch.Tensor]) -> torch.Tensor:
        for i, layer in enumerate(self.layers):
            x = layer(x, concat_tensors[-1 - i])
        return x


class DeepUnet(nn.Module):
    def __init__(
        self,
        kernel_size,
        n_blocks: int,
        en_de_layers: int = 5,
        inter_layers: int = 4,
        in_channels: int = 1,
        en_out_channels: int = 16,
    ) -> None:
        super().__init__()
        self.encoder = Encoder(in_channels, 128, en_de_layers, kernel_size, n_blocks, en_out_channels)
        self.intermediate = Intermediate(
            self.encoder.out_channel // 2, self.encoder.out_channel, inter_layers, n_blocks
        )
        self.decoder = Decoder(self.encoder.out_channel, en_de_layers, kernel_size, n_blocks)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        x, concat = self.encoder(x)
        return self.decoder(self.intermediate(x), concat)


class E2E(nn.Module):
    def __init__(
        self,
        n_blocks: int,
        n_gru: int,
        kernel_size,
        en_de_layers: int = 5,
        inter_layers: int = 4,
        in_channels: int = 1,
        en_out_channels: int = 16,
    ) -> None:
        super().__init__()
        self.unet = DeepUnet(kernel_size, n_blocks, en_de_layers, inter_layers, in_channels, en_out_channels)
        self.cnn = nn.Conv2d(en_out_channels, 3, 3, padding=1)
        if n_gru:
            self.fc = nn.Sequential(BiGRU(3 * 128, 256, n_gru), nn.Linear(512, 360), nn.Dropout(0.25), nn.Sigmoid())
        else:
            self.fc = nn.Sequential(nn.Linear(3 * 128, 360), nn.Dropout(0.25), nn.Sigmoid())

    def forward(self, mel: torch.Tensor) -> torch.Tensor:
        mel = mel.transpose(-1, -2).unsqueeze(1)
        x = self.cnn(self.unet(mel)).transpose(1, 2).flatten(-2)
        return self.fc(x)


class MelSpectrogram(nn.Module):
    def __init__(
        self,
        n_mel_channels: int,
        sampling_rate: int,
        win_length: int,
        hop_length: int,
        n_fft: int | None = None,
        mel_fmin: float = 0,
        mel_fmax: float | None = None,
        clamp: float = 1e-5,
    ) -> None:
        super().__init__()
        n_fft = win_length if n_fft is None else n_fft
        basis = librosa_mel(
            sr=sampling_rate, n_fft=n_fft, n_mels=n_mel_channels, fmin=mel_fmin, fmax=mel_fmax, htk=True
        )
        self.register_buffer("mel_basis", torch.from_numpy(basis).float())
        self.n_fft = n_fft
        self.hop_length = hop_length
        self.win_length = win_length
        self.clamp = clamp
        self.register_buffer("hann", torch.hann_window(win_length))

    def forward(self, audio: torch.Tensor, center: bool = True) -> torch.Tensor:
        fft = torch.stft(
            audio,
            n_fft=self.n_fft,
            hop_length=self.hop_length,
            win_length=self.win_length,
            window=self.hann.to(audio.device),
            center=center,
            return_complex=True,
        )
        magnitude = torch.sqrt(fft.real.pow(2) + fft.imag.pow(2))
        mel = torch.matmul(self.mel_basis.to(audio.device), magnitude)
        return torch.log(torch.clamp(mel, min=self.clamp))


class RMVPE:
    """16 kHz のモノラル波形 → フレームごとの F0 と確信度。閾値の既定は 0.03。"""

    HOP = 160
    SR = 16000
    CHUNK = 60 * SR  # 長い曲は 60 秒ずつ（GPU メモリ）

    def __init__(self, model_path: str, device: torch.device | str | None = None) -> None:
        if device is None:
            device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        self.device = torch.device(device)
        self.is_half = self.device.type == "cuda"
        self.mel_extractor = MelSpectrogram(128, self.SR, 1024, self.HOP, None, 30, 8000).to(self.device)
        model = E2E(4, 1, (2, 2))
        ckpt = torch.load(model_path, map_location="cpu", weights_only=True)
        model.load_state_dict(ckpt)
        model.eval()
        model = model.half() if self.is_half else model.float()
        self.model = model.to(self.device)
        cents = 20 * np.arange(360) + 1997.3794084376191
        self.cents_mapping = np.pad(cents, (4, 4))

    @torch.no_grad()
    def _hidden(self, audio: np.ndarray) -> np.ndarray:
        wave = torch.from_numpy(np.asarray(audio, dtype=np.float32)).to(self.device)
        if wave.dim() == 1:
            wave = wave.unsqueeze(0)
        mel = self.mel_extractor(wave, center=True)
        n_frames = mel.shape[-1]
        n_pad = 32 * ((n_frames - 1) // 32 + 1) - n_frames
        if n_pad > 0:
            mel = F.pad(mel, (0, n_pad))
        mel = mel.half() if self.is_half else mel.float()
        hidden = self.model(mel)[:, :n_frames]
        return hidden.squeeze(0).float().cpu().numpy()

    def infer(self, audio: np.ndarray, thred: float = 0.03) -> tuple[np.ndarray, np.ndarray]:
        """(f0 Hz, confidence)。無声は f0=0。"""
        audio = np.asarray(audio, dtype=np.float32)
        if audio.size <= self.CHUNK:
            hidden = self._hidden(audio)
        else:
            hop = self.HOP
            pieces = []
            pos = 0
            overlap = self.SR  # 1 秒
            while pos < audio.size:
                end = min(pos + self.CHUNK, audio.size)
                start = pos
                chunk = audio[start:end]
                hid = self._hidden(chunk)
                if pos > 0:
                    skip = overlap // hop
                    hid = hid[skip:]
                pieces.append(hid)
                if end >= audio.size:
                    break
                pos = end - overlap
            hidden = np.concatenate(pieces, axis=0)
        f0 = self._decode(hidden, thred=thred)
        confidence = hidden.max(axis=1)
        return f0, confidence

    def _decode(self, hidden: np.ndarray, thred: float) -> np.ndarray:
        cents = self._local_cents(hidden, thred=thred)
        f0 = 10 * (2 ** (cents / 1200))
        f0[f0 == 10] = 0
        return f0

    def _local_cents(self, salience: np.ndarray, thred: float) -> np.ndarray:
        center = np.argmax(salience, axis=1)
        padded = np.pad(salience, ((0, 0), (4, 4)))
        center = center + 4
        windows = np.stack([padded[i, c - 4 : c + 5] for i, c in enumerate(center)])
        mapping = np.stack([self.cents_mapping[c - 4 : c + 5] for c in center])
        divided = np.sum(windows * mapping, axis=1) / np.maximum(np.sum(windows, axis=1), 1e-8)
        divided[padded.max(axis=1) <= thred] = 0
        return divided
