"""BTC モデル（推論だけ）。

構造は jayg996/BTC-ISMIR19 と同じ。重みは ChordMini の BTC CL
（``btc_model_best.pth``。MIT）を読む。
"""

from __future__ import annotations

from typing import Any

import torch
import torch.nn as nn
import torch.nn.functional as F

from .modules import BiDirSelfAttentionLayers, SoftmaxOutputLayer

__all__ = ["BTC_CONFIG", "BTCModel"]

BTC_CONFIG: dict[str, Any] = {
    "feature_size": 144,
    "hidden_size": 128,
    "num_layers": 8,
    "num_heads": 4,
    "total_key_depth": 128,
    "total_value_depth": 128,
    "filter_size": 128,
    "timestep": 108,
    "num_chords": 170,
    "input_dropout": 0.2,
    "layer_dropout": 0.2,
    "attention_dropout": 0.2,
    "relu_dropout": 0.2,
}


class BTCModel(nn.Module):
    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__()
        cfg = {**BTC_CONFIG, **(config or {})}
        self.timestep = int(cfg["timestep"])
        self.self_attn_layers = BiDirSelfAttentionLayers(
            cfg["feature_size"],
            cfg["hidden_size"],
            cfg["num_layers"],
            cfg["num_heads"],
            cfg["total_key_depth"],
            cfg["total_value_depth"],
            cfg["filter_size"],
            self.timestep,
            cfg["input_dropout"],
            cfg["layer_dropout"],
            cfg["attention_dropout"],
            cfg["relu_dropout"],
        )
        self.output_layer = SoftmaxOutputLayer(cfg["hidden_size"], cfg["num_chords"])

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """(batch, time, 144) → 各フレームの logits (batch, time, 170)。108 フレームずつ重ねずに通す。"""
        if x.dim() == 4 and x.size(1) == 1:
            x = x.squeeze(1)
        original = x.shape[1]
        if original == 0:
            return x.new_zeros(x.shape[0], 0, self.output_layer.output_size)
        chunks = []
        pos = 0
        while pos < original:
            chunk = x[:, pos : pos + self.timestep, :]
            if chunk.shape[1] < self.timestep:
                pad = chunk.new_zeros(chunk.shape[0], self.timestep - chunk.shape[1], chunk.shape[2])
                chunk = torch.cat((chunk, pad), dim=1)
            attn_out, _ = self.self_attn_layers(chunk)
            chunks.append(self.output_layer(attn_out))
            pos += self.timestep
        return torch.cat(chunks, dim=1)[:, :original, :]

    def predict(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        logits = self(x)
        probs = F.softmax(logits, dim=-1)
        return probs.argmax(dim=-1), probs.max(dim=-1).values
