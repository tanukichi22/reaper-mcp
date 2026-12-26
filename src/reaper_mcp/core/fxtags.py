r"""REAPER の FX 分類（FX ブラウザの Categories / Developer / Folders）を読む。

**ReaScript に FX のカテゴリを返す API は無い。** FX ブラウザが出している分類は
リソースフォルダの ini に入っていて、どちらもただのテキストなので
REAPER への往復なしで読める。

  reaper-fxtags.ini     ``[developer]`` / ``[category]``（REAPER 同梱のタグ）
  reaper-fxfolders.ini  ユーザーが FX ブラウザで作ったフォルダ

キーは ``EnumInstalledFX`` の ident をファイル名だけにして、
英数字・``.``・``_`` 以外を ``_`` に潰したもの。実機で確認した対応:

  C:\...\FabFilter Pro-C 2 (Mono).dll          -> FabFilter_Pro_C_2__Mono_.dll
  C:\...\WaveShell1-VST3 9.92_x64.vst3<623476  -> WaveShell1_VST3_9.92_x64.vst3<623476
  com.FabFilter.preset-discovery.Pro-R.1       -> そのまま

最後の 1 行が効く。**CLAP の ident はパスではない**ので潰すと当たらなくなる。
``<`` の後ろ（シェルプラグインの ID）も潰してはいけない。

JS は fxtags に載らない（実機 798 個中 232 個が JS）。ただし ident が
``delay/delay_chorus`` のようにフォルダ付きなので、フォルダ名がカテゴリと
読めるときだけ ``_JS_FOLDER_CATEGORY`` で拾う。作者名のフォルダ
（``sstillwell`` など）はカテゴリ不明のままにする
——**当てずっぽうで分類するくらいなら「不明」と言う方がいい。**
"""

from __future__ import annotations

import dataclasses
import functools
import re
from pathlib import Path
from typing import Any

from .paths import reaper_resource_dirs

__all__ = [
    "FxTags",
    "load_tags",
    "tag_key",
    "split_name",
    "describe",
    "TAGS_FILENAME",
    "FOLDERS_FILENAME",
]

TAGS_FILENAME = "reaper-fxtags.ini"
FOLDERS_FILENAME = "reaper-fxfolders.ini"

_UNSAFE = re.compile(r"[^A-Za-z0-9._]")

#: JS のフォルダ名 -> fxtags と同じカテゴリ語彙。載っていないフォルダは分類しない。
_JS_FOLDER_CATEGORY = {
    "analysis": "Analyzer",
    "meters": "Analyzer",
    "delay": "Delay",
    "dynamics": "Dynamics",
    "filters": "Filter",
    "guitar": "Guitar",
    "loopsamplers": "Sampler",
    "midi": "MIDI",
    "pitch": "Pitch Shift",
    "synthesis": "Synth",
    "utility": "Tools",
    "waveshapers": "Distortion",
}

#: カテゴリでも作者でもない JS のフォルダ。メーカー名として出すと嘘になる。
_JS_NOT_AUTHOR = {"misc", "old_unsupported", "presets", "custom", "jsfx"}


def tag_key(ident: str) -> str:
    """``EnumInstalledFX`` の ident を fxtags.ini のキーに変換する。"""
    head, sep, shell = ident.partition("<")
    if "/" not in head and "\\" not in head:
        return ident  # CLAP の逆ドメイン ID。パスではないので潰さない
    base = head.replace("\\", "/").rsplit("/", 1)[-1]
    return _UNSAFE.sub("_", base) + sep + shell


def js_category(ident: str) -> str | None:
    """JS の ident（``delay/delay_chorus``）のフォルダからカテゴリを引く。"""
    folder, sep, _rest = ident.replace("\\", "/").partition("/")
    if not sep:
        return None
    return _JS_FOLDER_CATEGORY.get(folder.lower())


@dataclasses.dataclass(frozen=True)
class FxTags:
    """1 回分の読み取り結果。"""

    developer: dict[str, str] = dataclasses.field(default_factory=dict)
    category: dict[str, str] = dataclasses.field(default_factory=dict)
    #: フォルダ名 -> そのフォルダに入っている tag_key の集合
    folders: dict[str, set[str]] = dataclasses.field(default_factory=dict)
    sources: tuple[Path, ...] = ()

    @property
    def available(self) -> bool:
        return bool(self.developer or self.category or self.folders)

    @functools.cached_property
    def developer_names(self) -> frozenset[str]:
        """タグに出てくるメーカー名の集合。JS の括弧を信じてよいかの判定に使う。"""
        return frozenset(self.developer.values())


def _read_lines(path: Path) -> list[str]:
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    return raw.decode("utf-8", errors="replace").splitlines()


def _parse_tags(path: Path) -> tuple[dict[str, str], dict[str, str]]:
    """``reaper-fxtags.ini`` を ``([developer], [category])`` に分解する。"""
    developer: dict[str, str] = {}
    category: dict[str, str] = {}
    target: dict[str, str] | None = None
    for line in _read_lines(path):
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().lower()
            target = {"developer": developer, "category": category}.get(section)
            continue
        if target is None or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if key and value:
            target[key] = value
    return developer, category


def _parse_folders(path: Path) -> dict[str, set[str]]:
    """``reaper-fxfolders.ini`` を ``{フォルダ名: {tag_key}}`` にする。

    ``[Folders]`` の ``Name0`` / ``Id0`` の対が名前と ``[FolderN]`` を結び、
    ``[FolderN]`` の ``ItemN`` がプラグインのフルパス（``<`` 付きもある）。
    """
    sections: dict[str, dict[str, str]] = {}
    current: dict[str, str] | None = None
    for line in _read_lines(path):
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            current = sections.setdefault(line[1:-1].strip().lower(), {})
            continue
        if current is None or "=" not in line:
            continue
        key, _, value = line.partition("=")
        current[key.strip()] = value.strip()

    index = sections.get("folders", {})
    out: dict[str, set[str]] = {}
    for key, name in index.items():
        if not key.lower().startswith("name"):
            continue
        suffix = key[4:]
        folder_id = index.get(f"Id{suffix}", suffix)
        items = sections.get(f"folder{folder_id}".lower(), {})
        keys = {
            tag_key(value)
            for item_key, value in items.items()
            if item_key.lower().startswith("item") and value
        }
        if name and keys:
            out.setdefault(name, set()).update(keys)
    return out


_cache: dict[Path, tuple[tuple[float, ...], FxTags]] = {}


def load_tags(resource_dir: Path | None = None) -> FxTags:
    """FX タグを読む。ini の mtime が変わらない限りキャッシュを返す。

    REAPER は**プラグインを再スキャンしたときに ini を書き換える**ので、
    mtime を見ていれば「入れたばかりのプラグインが出てこない」を避けられる。
    """
    dirs = [resource_dir] if resource_dir is not None else reaper_resource_dirs()
    for base in dirs:
        tags_path = base / TAGS_FILENAME
        folders_path = base / FOLDERS_FILENAME
        if not tags_path.is_file() and not folders_path.is_file():
            continue

        stamp = tuple(
            p.stat().st_mtime if p.is_file() else -1.0 for p in (tags_path, folders_path)
        )
        cached = _cache.get(base)
        if cached is not None and cached[0] == stamp:
            return cached[1]

        developer, category = _parse_tags(tags_path)
        tags = FxTags(
            developer=developer,
            category=category,
            folders=_parse_folders(folders_path),
            sources=tuple(p for p in (tags_path, folders_path) if p.is_file()),
        )
        _cache[base] = (stamp, tags)
        return tags
    return FxTags()


# --------------------------------------------------------------------------
# 名前の読み解き。``EnumInstalledFX`` の name は
# "VST3i: ACE Bridge 2 (ACE Studio) (6 out)" のような決まった形をしている。
# --------------------------------------------------------------------------

_INSTRUMENT_KINDS = {"VST", "VST3", "AU", "CLAP", "DX", "LV2"}
#: **この種別だけ** REAPER が "名前 (メーカー)" の形で表示名を組み立てる。
#: JS は作者が好きに名前を付けるので、末尾の括弧はメーカーとは限らない
#: （実機に "JS: Delay (Lo-Fi)" "JS: Distortion (Fuzz)" がある）。
#: 内蔵の "動画プロセッサ(&V)" の "(&V)" は Windows のアクセラレータキー。
_VENDOR_IN_NAME_KINDS = _INSTRUMENT_KINDS | {kind + "i" for kind in _INSTRUMENT_KINDS}
#: 末尾に付く入出力数・アーキテクチャの注記。メーカー名ではない。
#: 実機にある形: "(6 out)" "(32 out)" "(2->70ch)" "(x86)"。
_NOISE_SUFFIX = re.compile(
    r"\s*\((?:[\d\s\->x/]+(?:in|out|ch)|x86|x64|mono|stereo)\)\s*$", re.I
)
_TRAILING_PAREN = re.compile(r"\(([^()]+)\)\s*$")


def split_name(name: str) -> tuple[str, bool, str | None]:
    """表示名を ``(種別, 楽器か, 末尾の括弧の中身)`` に分ける。

    種別は "VST3" / "JS" / "CLAP" など。接頭辞が無い REAPER 内蔵は "REAPER"。
    括弧の中身が**メーカーとして使えるかどうかの判断はここではしない**
    （種別ごとに違うので ``describe`` が決める）。
    """
    kind = "REAPER"
    body = name
    head, sep, rest = name.partition(": ")
    if sep and " " not in head:
        kind, body = head, rest

    instrument = kind.endswith("i") and kind[:-1] in _INSTRUMENT_KINDS

    trimmed = body
    while True:
        stripped = _NOISE_SUFFIX.sub("", trimmed)
        if stripped == trimmed:
            break
        trimmed = stripped

    paren = None
    match = _TRAILING_PAREN.search(trimmed)
    if match:
        paren = match.group(1).strip() or None
    return kind, instrument, paren


def _vendor(kind: str, paren: str | None, ident: str, tags: FxTags) -> str | None:
    """タグに無いプラグインのメーカーを、名前と置き場所から推し量る。"""
    if kind in _VENDOR_IN_NAME_KINDS:
        return paren
    if kind != "JS":
        return None
    # JS は括弧が説明文のことが多い。**他のプラグインのメーカーとして
    # 実在する名前のときだけ**信じる（"(Cockos)" は通り "(Fuzz)" は落ちる）。
    if paren and paren in tags.developer_names:
        return paren
    # それ以外は置き場所のフォルダ名。作者名であることが多く
    # （"sstillwell" "Liteon" "Till"）、カテゴリ名のフォルダなら作者ではない。
    folder, sep, _rest = ident.replace("\\", "/").partition("/")
    key = folder.lower()
    if sep and key not in _JS_FOLDER_CATEGORY and key not in _JS_NOT_AUTHOR:
        return folder
    return None


def describe(name: str, ident: str, tags: FxTags) -> dict[str, Any]:
    """1 個のプラグインを、名前・ident・タグから組み立てる。"""
    key = tag_key(ident)
    kind, instrument, paren = split_name(name)

    raw_category = tags.category.get(key)
    categories = [part.strip() for part in raw_category.split("|")] if raw_category else []
    if not categories and kind == "JS":
        guess = js_category(ident)
        if guess:
            categories = [guess]

    entry: dict[str, Any] = {
        "name": name,
        "type": kind,
        "categories": categories,
        "vendor": tags.developer.get(key) or _vendor(kind, paren, ident, tags),
    }
    if instrument:
        entry["instrument"] = True
    in_folders = sorted(folder for folder, keys in tags.folders.items() if key in keys)
    if in_folders:
        entry["folders"] = in_folders
    return entry
