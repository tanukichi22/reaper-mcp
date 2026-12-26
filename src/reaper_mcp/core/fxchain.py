"""保存した FX チェーン（``.RfxChain``）の読み書き。

**REAPER を呼ばない純粋な処理だけを置く。** チャンクからの切り出し、ファイルの見出し行の読み取り、
名前の検証と解決、メモの読み書き。REAPER との往復は ``ops/chain.py`` と ``ops/fx.py`` がやる。

``.RfxChain`` の中身は、トラックのステートチャンクの ``<FXCHAIN>`` の中身から
ウィンドウの状態（``SHOW`` / ``LASTSEL`` / ``DOCKED``）を除いたもの（実測）。
独自形式を作らないので、ここで保存したものは REAPER の FX チェーンメニューからも読める。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .fxtags import split_name

__all__ = [
    "CHAINS_DIRNAME",
    "CHAIN_EXT",
    "NOTES_FILENAME",
    "NOTES_RELPATH",
    "ChainFx",
    "ChainInfo",
    "FxBlock",
    "normalize_chain_name",
    "extract_fx_blocks",
    "chain_text",
    "read_chain_fx",
    "short_fx_name",
    "list_chains",
    "resolve_chain",
    "write_chain",
    "load_notes",
    "save_note",
]

CHAINS_DIRNAME = "FXChains"
CHAIN_EXT = ".RfxChain"
#: チェーンのメモ。リソースフォルダの reaper-mcp/ の下（設定メモと同じ場所）。無くても全部動く
NOTES_FILENAME = "chain-notes.json"
NOTES_RELPATH = Path("reaper-mcp") / NOTES_FILENAME

#: FX 1 個の見出しになるブロック。``<CONTAINER`` は入れ子の FX をまとめたもの
_FX_BLOCK_TAGS = ("VST", "AU", "CLAP", "JS", "DX", "LV2", "VIDEO_EFFECT", "CONTAINER")
#: Windows でファイル名に使えない文字（制御文字は別に弾く）
_BAD_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')
_RESERVED = frozenset(
    ["con", "prn", "aux", "nul"]
    + [f"com{i}" for i in range(1, 10)]
    + [f"lpt{i}" for i in range(1, 10)]
)


# --------------------------------------------------------------------------
# 名前
# --------------------------------------------------------------------------


def normalize_chain_name(name: Any) -> str:
    """``"vocal/lead"`` の形に揃える（``FXChains/`` からの相対、拡張子なし、``/`` 区切り）。

    ``\\`` は ``/`` に直し、``.RfxChain`` は付いていれば外す。
    ``..`` や絶対パスで ``FXChains/`` の外に書けないようにする。
    """
    if not isinstance(name, str):
        raise TypeError(f'チェーンの名前は文字列で指定してください（例 "vocal"）: {name!r}')
    raw = name.strip().replace("\\", "/")
    if raw.lower().endswith(CHAIN_EXT.lower()):
        raw = raw[: -len(CHAIN_EXT)]
    if not raw:
        raise ValueError('チェーンの名前が空です（例 "vocal" / "vocal/lead"）')
    if raw.startswith("/"):
        raise ValueError(
            f"チェーンの名前は FXChains フォルダからの相対名で指定してください（絶対パス不可）: {name!r}"
        )
    parts = raw.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise ValueError(f"チェーンの名前に空・'.'・'..' の区切りは使えません: {name!r}")
        if _BAD_CHARS.search(part):
            raise ValueError(
                f'チェーンの名前に使えない文字があります（< > : " | ? * と制御文字）: {name!r}'
            )
        if part != part.strip() or part.endswith("."):
            raise ValueError(f"チェーンの名前の各部分は空白やドットで始め・終えられません: {name!r}")
        if part.split(".")[0].lower() in _RESERVED:
            raise ValueError(f"'{part}' は Windows で予約された名前なので使えません")
    return "/".join(parts)


# --------------------------------------------------------------------------
# チャンク
# --------------------------------------------------------------------------


def _tokens(line: str) -> list[str]:
    """チャンク 1 行を語に分ける。空白を含む語は ``"`` / ``'`` / `````` で囲まれている。"""
    out: list[str] = []
    i, n = 0, len(line)
    while i < n:
        c = line[i]
        if c.isspace():
            i += 1
            continue
        if c in "\"'`":
            end = line.find(c, i + 1)
            if end < 0:
                end = n
            out.append(line[i + 1 : end])
            i = end + 1
            continue
        start = i
        while i < n and not line[i].isspace():
            i += 1
        out.append(line[start:i])
    return out


def _walk(lines: list[str]):
    """``(行, その行の手前の深さ)`` を返す。``<`` で 1 つ潜り、``>`` だけの行で 1 つ戻る。"""
    depth = 0
    for line in lines:
        s = line.strip()
        yield line, depth
        if s.startswith("<"):
            depth += 1
        elif s == ">":
            depth -= 1


@dataclass(frozen=True)
class FxBlock:
    """チェーン内の FX 1 個ぶんの行（``BYPASS`` 行から次の ``BYPASS`` 行の手前まで）。"""

    guid: str | None
    lines: tuple[str, ...]


def extract_fx_blocks(track_chunk: str) -> list[FxBlock]:
    """トラックのステートチャンクから、FX チェーンの FX を 1 個ずつ取り出す。

    対象は ``<TRACK`` 直下の ``<FXCHAIN`` だけ。入力 FX（``<FXCHAIN_REC``）と
    アイテムの FX（``<TAKEFX``、``<ITEM`` の中）は拾わない。FX が無ければ空。
    """
    lines = track_chunk.splitlines()
    start = None
    for i, (line, depth) in enumerate(_walk(lines)):
        toks = line.split()
        if depth == 1 and toks and toks[0] == "<FXCHAIN":
            start = i
            break
    if start is None:
        return []

    inner: list[str] = []
    for line, depth in _walk(lines[start + 1 :]):
        if depth == 0 and line.strip() == ">":
            break
        inner.append(line)

    blocks: list[list[str]] = []
    for line, depth in _walk(inner):
        s = line.strip()
        if depth == 0 and s.startswith("BYPASS"):
            blocks.append([])
        if not blocks:
            continue  # 先頭の BYPASS より前はウィンドウの状態（SHOW / LASTSEL / DOCKED）
        if depth == 0 and s.startswith("FLOAT "):
            # ウィンドウが開いていた印。そのまま保存すると読み込んだ瞬間に開く
            line = line.replace("FLOAT ", "FLOATPOS ", 1)
        blocks[-1].append(line)

    out = []
    for block in blocks:
        guid = None
        for line, depth in _walk(block):
            toks = line.split()
            if depth == 0 and len(toks) >= 2 and toks[0] == "FXID":
                guid = toks[1]
                break
        out.append(FxBlock(guid=guid, lines=tuple(block)))
    return out


def chain_text(blocks: list[FxBlock]) -> str:
    """``.RfxChain`` の中身。"""
    return "\n".join(line for block in blocks for line in block.lines) + "\n"


# --------------------------------------------------------------------------
# ファイルの見出し
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ChainFx:
    name: str
    bypassed: bool = False

    @property
    def instrument(self) -> bool:
        return split_name(self.name)[1]


def _fx_name(toks: list[str]) -> str | None:
    tag = toks[0][1:]
    if tag not in _FX_BLOCK_TAGS:
        return None
    if tag == "JS":
        return f"JS: {toks[1]}" if len(toks) > 1 else "JS"
    if tag == "CONTAINER":
        return "Container"
    return toks[1] if len(toks) > 1 else tag


def read_chain_fx(text: str) -> list[ChainFx]:
    """``.RfxChain`` の中の FX を並び順に返す。base64 の中身は解釈しない。"""
    out: list[ChainFx] = []
    bypassed = False
    for line, depth in _walk(text.splitlines()):
        if depth != 0:
            continue
        s = line.strip()
        if s.startswith("BYPASS"):
            toks = s.split()
            bypassed = len(toks) > 1 and toks[1] == "1"
        elif s.startswith("<"):
            name = _fx_name(_tokens(s))
            if name is not None:
                out.append(ChainFx(name=name, bypassed=bypassed))
            bypassed = False
    return out


def short_fx_name(name: str) -> str:
    """``VST3: Pro-Q 3 (FabFilter)`` → ``Pro-Q 3``。目次を短くするためだけに使う。"""
    head, sep, rest = name.partition(": ")
    body = rest if sep and " " not in head else name
    return re.sub(r"\s*\([^()]*\)\s*$", "", body).strip() or name


# --------------------------------------------------------------------------
# 一覧と解決
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ChainInfo:
    name: str  # "vocal/lead"
    path: Path
    fx: tuple[ChainFx, ...] = field(default_factory=tuple)
    note: str | None = None

    @property
    def relpath(self) -> str:
        """``TrackFX_AddByName`` に渡す形（``FXChains/`` からの相対、``/`` 区切り）。"""
        return f"{self.name}{self.path.suffix}"

    @property
    def instrument(self) -> bool:
        return any(one.instrument for one in self.fx)

    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "fx": [short_fx_name(f.name) for f in self.fx]}
        if self.instrument:
            out["instrument"] = True
        if self.note:
            out["note"] = self.note
        return out


_read_cache: dict[Path, tuple[tuple[float, int], tuple[ChainFx, ...]]] = {}


def _read_fx_cached(path: Path) -> tuple[ChainFx, ...]:
    st = path.stat()
    stamp = (st.st_mtime, st.st_size)
    cached = _read_cache.get(path)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    fx = tuple(read_chain_fx(path.read_text(encoding="utf-8", errors="replace")))
    _read_cache[path] = (stamp, fx)
    return fx


def list_chains(resource_dir: Path) -> list[ChainInfo]:
    """``FXChains/`` 以下の ``.RfxChain`` を全部（サブフォルダも）。名前順。"""
    root = resource_dir / CHAINS_DIRNAME
    if not root.is_dir():
        return []
    notes = load_notes(resource_dir)
    out = []
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() != CHAIN_EXT.lower():
            continue
        name = path.relative_to(root).with_suffix("").as_posix()
        try:
            fx = _read_fx_cached(path)
        except OSError:
            continue
        note = notes.get(name, {}).get("note") if isinstance(notes.get(name), dict) else None
        out.append(ChainInfo(name=name, path=path, fx=fx, note=note))
    out.sort(key=lambda c: c.name.casefold())
    return out


def resolve_chain(chains: list[ChainInfo], name: str) -> ChainInfo:
    """名前 → チェーン。相対名の完全一致 > ファイル名だけの完全一致（1 つのとき）。

    外れたら候補（部分一致、無ければ全部）を添えてエラーにする。
    """
    want = normalize_chain_name(name).casefold()
    for chain in chains:
        if chain.name.casefold() == want:
            return chain
    base = [c for c in chains if c.name.rsplit("/", 1)[-1].casefold() == want]
    if len(base) == 1:
        return base[0]
    if len(base) > 1:
        raise ValueError(
            f"'{name}' という名前のチェーンが複数のフォルダにあります -> "
            + " / ".join(c.name for c in base)
            + "。フォルダ付きの名前で指定してください"
        )
    if not chains:
        raise ValueError(
            f"チェーン '{name}' はありません。保存済みのチェーンは 1 つもありません"
            "（save_chain でトラックの FX を保存できます）"
        )
    near = [c.name for c in chains if want in c.name.casefold()]
    shown = near or [c.name for c in chains]
    label = "候補" if near else "保存済み"
    more = f" ほか {len(shown) - 20} 件" if len(shown) > 20 else ""
    raise ValueError(f"チェーン '{name}' はありません。{label}: " + " / ".join(shown[:20]) + more)


# --------------------------------------------------------------------------
# 書き込み
# --------------------------------------------------------------------------


def _atomic_write(path: Path, text: str) -> None:
    """一時ファイルに書いてから置き換える。途中で落ちても壊れたファイルを残さない。

    改行は OS に合わせる（REAPER が Windows で書くものは CRLF。LF でも読める）。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=path.suffix, dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_chain(resource_dir: Path, name: str, text: str, *, overwrite: bool) -> tuple[Path, bool]:
    """``FXChains/<name>.RfxChain`` に書く。返り値は ``(パス, 上書きしたか)``。

    既にあって ``overwrite`` でなければ、中の FX 名を添えてエラーにする。
    """
    name = normalize_chain_name(name)
    root = resource_dir / CHAINS_DIRNAME
    path = root.joinpath(*name.split("/")).with_suffix(CHAIN_EXT)
    existed = path.exists()
    if existed and not overwrite:
        try:
            text_now = path.read_text(encoding="utf-8", errors="replace")
            inside = [short_fx_name(f.name) for f in read_chain_fx(text_now)]
        except OSError:
            inside = []
        detail = f"（中身: {' / '.join(inside)}）" if inside else ""
        raise ValueError(
            f"チェーン '{name}' は既にあります{detail}。"
            "上書きするなら overwrite=true、残すなら別の名前にしてください"
        )
    _atomic_write(path, text)
    _read_cache.pop(path, None)
    return path, existed


def load_notes(resource_dir: Path) -> dict[str, Any]:
    """メモ。ファイルが無い・壊れているときは空（メモが無くてもチェーンは使える）。"""
    try:
        data = json.loads((resource_dir / NOTES_RELPATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_note(resource_dir: Path, name: str, note: str) -> None:
    """メモを書く。空文字なら消す。"""
    name = normalize_chain_name(name)
    notes = load_notes(resource_dir)
    entry = notes.get(name) if isinstance(notes.get(name), dict) else {}
    if note:
        entry = {**entry, "note": note}
        notes[name] = entry
    else:
        entry = {k: v for k, v in entry.items() if k != "note"}
        if entry:
            notes[name] = entry
        else:
            notes.pop(name, None)
    text = json.dumps(dict(sorted(notes.items())), ensure_ascii=False, indent=2) + "\n"
    _atomic_write(resource_dir / NOTES_RELPATH, text)
