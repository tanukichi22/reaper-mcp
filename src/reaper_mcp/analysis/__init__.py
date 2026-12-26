"""解析。追加インストール ``[analysis]``（numpy / soundfile）の中身。

**この ``__init__`` は numpy を import しない。** サーバは ``[analysis]`` 無しでも起動し、
ラウドネスとトゥルーピーク（REAPER が測る）はそのまま使える。

| モジュール | 依存 | 使うところ |
|---|---|---|
| ``result.py`` | なし | 推定値（テンポ・キー）の返り値の形。音声の解析と採譜で共有する |
| ``key.py`` | なし | 12 半音の重み → 24 キーの候補。音声のクロマでも MIDI の音高でも通せる |
| ``tempo.py`` | なし | テンポの倍・半分の組と、組どうしの一致 |
| ``audio.py`` | numpy / soundfile | 少しずつ読む・STFT・帯域・立ち上がり・クロマ |

向きは ``transcribe/``（採譜）からこちらへだけ。ここから torch も ``transcribe/`` も import しない。
"""

from __future__ import annotations

__all__ = ["INSTALL_HINT", "missing_dependency"]

#: [analysis] が無いときに LLM に届ける文。直し方をそのまま書く。
INSTALL_HINT = (
    "スペクトル・BPM・キーの解析には追加パッケージが要ります"
    "（ラウドネスとトゥルーピークはこのままで測れます）。"
    'リポジトリで uv pip install -e ".[analysis]" を実行して、MCP サーバを再起動してください'
)


def missing_dependency() -> str | None:
    """``[analysis]`` が使えなければ理由（LLM に渡す文）を、使えれば None を返す。

    soundfile は libsndfile を読み込めないと ``OSError`` を出すので、それも「無い」と数える。
    """
    try:
        import numpy  # noqa: F401
        import soundfile  # noqa: F401
    except (ImportError, OSError) as exc:
        return f"{INSTALL_HINT}（{type(exc).__name__}: {exc}）"
    return None
