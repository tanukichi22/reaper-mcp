"""L1 ops: 音声の解析（``analyze_audio`` の中身）。

測る場所は 2 つに分かれる。

- **ラウドネス・トゥルーピーク**: REAPER の ``CalculateNormalization``。依存ゼロで、
  REAPER が開けるファイル（mp3 / m4a も）なら何でも測れ、レンダダイアログやメーターと同じ実装
- **帯域・テンポ・キー**: ``analysis/audio.py``（``[analysis]``）。MCP サーバのプロセスで動き、REAPER は止まらない

実測（REAPER 7.62）がそのまま形を決めている。

1. ``CalculateNormalization`` は**測れないとき、エラーにならず gain 1（= target そのもの）を返す**。
   存在しないファイル・無音・無音の区間・ゲート（-70 LUFS）より小さい音のすべてでそうなる。
   ファイルの有無・長さ・サンプルレートを先に見て、gain がちょうど 1 なら「測れなかった」（null）にする
2. ``RENDER_STATS`` は設定次第で**モーダルのダイアログを出して REAPER を止める**。読まない（LRA は出さない）
3. 測っている間は REAPER の UI が止まる（5 分の wav で 4 項目 1.4 秒前後、mp3 で 3 秒前後）。
   ソースごとに往復を分け、2 本ぶんを続けて止めない

往復は「解決（ms）1 回 ＋ ラウドネスを測るソースの数」。結果は (パス, サイズ, 更新日時) をキーに
プロセス内で覚えておく（ディスクには書かない）。
"""

from __future__ import annotations

import copy
import os
import re
from collections import OrderedDict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ..analysis import missing_dependency
from ..analysis.key import key_relation
from ..analysis.tempo import tempos_match
from ..core.luagen import build_chunk, lua_literal
from ..core.units import UnitError, parse_duration, parse_position
from ..transport.base import Transport

__all__ = [
    "analyze_audio",
    "parse_range",
    "clear_cache",
    "MEASURES",
    "AUDIO_MEASURES",
    "LOUDNESS_MODES",
    "MAX_SECTIONS",
    "DEFAULT_TIMEOUT",
]

MEASURES = ("loudness", "spectrum", "tempo", "key")
AUDIO_MEASURES = ("spectrum", "tempo", "key")

#: CalculateNormalization の normalizeTo。RMS-I と peak は要望に無いので測らない。
LOUDNESS_MODES: tuple[tuple[str, int], ...] = (
    ("lufs_i", 0),
    ("lufs_s_max", 5),
    ("lufs_m_max", 4),
    ("true_peak_dbtp", 3),
)

#: 区間ごとのラウドネス。1 区間 LUFS-I 1 回で、16 秒 × 18 区間が合計 0.24 秒。
MAX_SECTIONS = 200
#: 区間が短いと LUFS-I は低めに出る（実測。-20.04 LUFS の正弦波で 5 秒 -0.10 / 2 秒 -0.34 / 1 秒 -0.76 LU）。
#: 最後の区間がこれより短ければ、1 つ前にまとめる。
MIN_SECTION_SECONDS = 5.0

#: CalculateNormalization の target。**測れないときの gain 1 と見分けるため、丸い値を避ける。**
#: target 0 だと、トゥルーピークがちょうど 0.0 dBTP のファイルも gain 1 になる。
NORMALIZE_TARGET = -37.5

#: これより小さい値は「測れなかった」として null にする（念のため。実測では gain 1 で返ってくる）。
QUIETEST_DB = -150.0

UNMEASURED = "無音か、ゲート（-70 LUFS）より小さい音"

DEFAULT_TIMEOUT = 120.0
CACHE_SIZE = 64

_GUID_RE = re.compile(r"^\s*\{[0-9A-Fa-f-]+\}\s*$")
_RANGE_RE = re.compile(r"^\s*(.+?)\s*(?:-|~|〜|～|–)\s*(.+?)\s*$")

_SOURCE_EXAMPLES = '音声ファイルのパス（例 "D:/ref/song.mp3"）か、list_items が返すアイテムの guid（"{...}"）'
_RANGE_EXAMPLES = '"0:30-1:00" / [30, 60]（秒）'


# --------------------------------------------------------------------------
# 引数
# --------------------------------------------------------------------------


def _measures(measure: Any) -> list[str]:
    if measure is None:
        return list(MEASURES)
    values = [measure] if isinstance(measure, str) else measure
    if not isinstance(values, (list, tuple)) or not values:
        raise ValueError(f"measure は {' / '.join(MEASURES)} の配列で指定してください（省略で全部）")
    unknown = [v for v in values if v not in MEASURES]
    if unknown:
        raise ValueError(
            f"measure に知らない項目があります: {', '.join(map(str, unknown))}"
            f"（使えるのは {' / '.join(MEASURES)}）"
        )
    return [m for m in MEASURES if m in values]


def _source_spec(value: Any, what: str) -> dict[str, str]:
    if not isinstance(value, str) or not value.strip():
        raise TypeError(f"{what} には{_SOURCE_EXAMPLES}を渡してください: {value!r}")
    text = value.strip()
    if _GUID_RE.match(text):
        return {"kind": "item", "guid": text}
    # 絶対パスはここで確かめる。相対パスの基準はプロジェクトなので REAPER 側で解決する
    if os.path.isabs(text) and not Path(text).is_file():
        raise ValueError(f"{what} のファイルがありません: {text}")
    return {"kind": "file", "path": text}


def _seconds_in_file(value: Any) -> float:
    spec = parse_position(value)
    if spec["kind"] != "sec":
        raise UnitError(
            f"range はファイルの中の時間（秒か 分:秒）で指定してください: {value!r}"
            f"（小節はファイルに無いので使えません。例 {_RANGE_EXAMPLES}）"
        )
    return float(spec["value"])


def parse_range(value: Any) -> tuple[float, float] | None:
    """``"0:30-1:00"`` / ``[30, 60]`` / ``["0:30", "1:00"]`` → (開始秒, 終了秒)。"""
    if value is None:
        return None
    if isinstance(value, str):
        m = _RANGE_RE.match(value)
        if not m:
            raise UnitError(f"range を解釈できません: {value!r}（例 {_RANGE_EXAMPLES}）")
        parts: Sequence[Any] = (m.group(1), m.group(2))
    elif isinstance(value, (list, tuple)):
        if len(value) != 2:
            raise ValueError(f"range は [開始, 終了] の 2 要素です（例 {_RANGE_EXAMPLES}）")
        parts = value
    else:
        raise TypeError(f"range は {_RANGE_EXAMPLES} で指定してください: {value!r}")
    start, stop = (_seconds_in_file(p) for p in parts)
    if stop <= start:
        raise ValueError(f"range の終わりが始まりより前です: {value!r}")
    return start, stop


def _section_seconds(value: Any) -> float | None:
    if value is None:
        return None
    spec = parse_duration(value)
    if spec["kind"] != "sec":
        raise UnitError(
            f"sections は秒で指定してください: {value!r}（例 10 / \"0:30\"。小節はファイルに無いので使えません）"
        )
    seconds = float(spec["value"])
    if seconds < MIN_SECTION_SECONDS:
        raise ValueError(
            f"sections は {MIN_SECTION_SECONDS:g} 秒以上で指定してください: {seconds:g}"
            "（これより短いと LUFS-I が低めに出ます。実測で 2 秒 -0.3 LU、1 秒 -0.8 LU）"
        )
    return seconds


# --------------------------------------------------------------------------
# REAPER: 解決
# --------------------------------------------------------------------------

_RESOLVE_LUA = r"""
local specs = __SPECS__

local function analysis_item(guid)
  local found = find_item_by_guid(guid)
  if found == nil then
    error(string.format("GUID %s のアイテムはありません（消されたか、別のプロジェクトのものです）。"
      .. "list_items で探し直してください", guid), 0)
  end
  local take = _R.GetActiveTake(found.item)
  local kind = item_kind(found.item, take)
  if kind ~= "audio" then
    error(string.format("アイテム %s は%sで、音声ファイルではありません。"
      .. "render で書き出してから、そのファイルを渡してください",
      guid, kind == "midi" and " MIDI アイテム" or "空のアイテム"), 0)
  end
  local info = take_source_info(take)
  if info == nil or info.path == "" then
    error(string.format("アイテム %s の元のファイルが分かりません", guid), 0)
  end
  if info.missing then
    error(string.format("アイテム %s のファイルが見つかりません: %s", guid, info.path), 0)
  end
  if info.section then
    -- 切り出し・逆再生のソースは、ファイルのどこを鳴らしているかを素直に読めない
    error(string.format("アイテム %s はソースの一部を切り出したもの（section）なので、"
      .. "ファイルのどこを鳴らしているかが分かりません。render で書き出してから渡してください", guid), 0)
  end
  -- 再生速度が 1 でないと、ファイルの BPM とトラック上で聴こえる BPM が違う
  local rate = _R.GetMediaItemTakeInfo_Value(take, "D_PLAYRATE")
  if math.abs(rate - 1.0) > 1e-9 then
    error(string.format("アイテム %s は再生速度が %.4g 倍なので、ファイルのテンポとトラック上で"
      .. "聴こえるテンポが違います。playrate を 1 に戻すか、render で書き出してから渡してください",
      guid, rate), 0)
  end
  local pos = item_pos(found.item)
  return info.path, _R.GetMediaItemTakeInfo_Value(take, "D_STARTOFFS"),
    _R.GetMediaItemInfo_Value(found.item, "D_LENGTH"),
    { guid = item_guid(found.item), track = track_name(found.tr),
      position = pos, position_mbt = time_to_mbt(pos) }
end

local out = arr({})
for i, s in ipairs(specs) do
  local path, offset, item_length, item = nil, 0.0, nil, nil
  if s.kind == "item" then
    path, offset, item_length, item = analysis_item(s.guid)
  else
    path = resolve_media_file(s.path)
  end
  -- 長さ 0 は不在・非対応形式をまとめて塞ぐ。**ここを飛ばすと 0 LUFS が返る**
  local src, length, is_qn = open_source(path)
  local samplerate = _R.GetMediaSourceSampleRate(src)
  local channels = _R.GetMediaSourceNumChannels(src)
  _R.PCM_Source_Destroy(src)
  if is_qn then
    error(string.format("'%s' は MIDI ファイルです。音を測るには render で書き出してから渡してください",
      path), 0)
  end
  if samplerate == nil or samplerate <= 0 then
    error(string.format("'%s' は REAPER が音として読めません（サンプルレート 0）", path), 0)
  end
  out[i] = { file = path, length = length, samplerate = samplerate, channels = channels,
             offset = offset, item_length = item_length, item = item }
end
return { sources = out }
"""


def _resolve(tr: Transport, specs: list[dict[str, str]]) -> list[dict[str, Any]]:
    body = _RESOLVE_LUA.replace("__SPECS__", lua_literal(specs))
    result = tr.call(build_chunk(body), undo=None)
    rows = list((result or {}).get("sources") or [])
    if len(rows) != len(specs):
        raise ValueError(f"REAPER が返したソースの数が合いません（{len(rows)} / {len(specs)}）")
    return rows


def _window(row: dict[str, Any], rng: tuple[float, float] | None) -> tuple[float, float, list[str]]:
    """ファイルの中で測る区間 [first, last) を決める。アイテムならアイテムに見えている区間。"""
    length = float(row["length"])
    first, last = 0.0, length
    notes: list[str] = []
    is_item = row.get("item_length") is not None
    if is_item:
        first = float(row.get("offset") or 0.0)
        last = first + float(row["item_length"])
        if first < 0.0:
            notes.append("アイテムの頭がソースより前にあるので、ソースの頭から測りました")
            first = 0.0
        if last > length + 1e-6:
            notes.append(
                "アイテムがソースより長いので、ソースの終わりまでを測りました"
                "（ループの繰り返しや後ろの無音は含みません）"
            )
            last = length
    if rng is not None:
        what = "アイテム" if is_item else "ファイル"
        start, stop = first + rng[0], first + rng[1]
        if start >= last - 1e-6:
            raise ValueError(
                f"range の開始 {rng[0]:g} 秒が{what}の長さ（{last - first:.1f} 秒）を超えています"
            )
        if stop > last + 1e-6:
            notes.append(f"range の終わりが{what}の長さを超えているので、終わりまでを測りました")
            stop = last
        first, last = start, stop
    if last - first <= 1e-6:
        raise ValueError(f"{row.get('file')} の測る区間の長さが 0 です")
    return first, last, notes


# --------------------------------------------------------------------------
# REAPER: ラウドネス
# --------------------------------------------------------------------------

_LOUDNESS_LUA = r"""
local path, first, last, whole = __PATH__, __FIRST__, __LAST__, __WHOLE__
local modes, sections, target = __MODES__, __SECTIONS__, __TARGET__

-- 解決から測るまでの間に消されても target の値を返さないよう、直前にもう一度見る
local src = _R.PCM_Source_CreateFromFile(path)
local length = (src ~= nil) and _R.GetMediaSourceLength(src) or 0
if src == nil or length == nil or length <= 0 or _R.GetMediaSourceSampleRate(src) <= 0 then
  if src ~= nil then _R.PCM_Source_Destroy(src) end
  error(string.format("'%s' を REAPER が音として読めません（消されたか、壊れています）", path), 0)
end

-- 返り値は target に合わせる倍率。測定値 = target − 20·log10(gain)。
-- **gain がちょうど 1 は「測れなかった」。** 無音・無音の区間・ゲートより小さい音・存在しないファイルで、
-- target に関係なく 1 が返る（実測）。0 LUFS として返すと「いちばん大きい」と読まれる
local function measure(mode, a, b)
  local gain = _R.CalculateNormalization(src, mode, target, a, b)
  if type(gain) ~= "number" or gain ~= gain or gain <= 0 or gain == math.huge or gain == 1.0 then
    return false
  end
  return target - 20.0 * math.log(gain, 10)
end

local t0 = _R.time_precise()
local a, b = first, last
if whole then a, b = 0, 0 end  -- (0, 0) はファイル全体
local levels = {}
for _, m in ipairs(modes) do levels[m[1]] = measure(m[2], a, b) end
local per = arr({})
for i, s in ipairs(sections) do per[i] = measure(0, s[1], s[2]) end
_R.PCM_Source_Destroy(src)
return { levels = levels, sections = per, ms = (_R.time_precise() - t0) * 1000.0 }
"""


def _level(value: Any, digits: int) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < QUIETEST_DB:
        return None
    return round(float(value), digits)


def _section_spans(first: float, last: float, step: float) -> list[tuple[float, float]]:
    spans: list[list[float]] = []
    at = first
    while at < last - 1e-6:
        spans.append([at, min(last, at + step)])
        at += step
    # 最後の区間が短いと値が低めに出る（MIN_SECTION_SECONDS）。1 つ前にまとめる
    if len(spans) > 1 and spans[-1][1] - spans[-1][0] < MIN_SECTION_SECONDS - 1e-6:
        tail = spans.pop()
        spans[-1][1] = tail[1]
    if len(spans) > MAX_SECTIONS:
        raise ValueError(
            f"sections が細かすぎます（{len(spans)} 区間。{MAX_SECTIONS} 区間まで）。区間を長くしてください"
        )
    return [(a, b) for a, b in spans]


def _loudness(
    tr: Transport,
    path: str,
    first: float,
    last: float,
    whole: bool,
    section_len: float | None,
    timeout: float | None,
) -> dict[str, Any]:
    spans = _section_spans(first, last, section_len) if section_len else []
    body = (
        _LOUDNESS_LUA.replace("__PATH__", lua_literal(path))
        .replace("__FIRST__", lua_literal(first))
        .replace("__LAST__", lua_literal(last))
        .replace("__WHOLE__", lua_literal(whole))
        .replace("__MODES__", lua_literal([[name, mode] for name, mode in LOUDNESS_MODES]))
        .replace("__SECTIONS__", lua_literal([[a, b] for a, b in spans]))
        .replace("__TARGET__", lua_literal(NORMALIZE_TARGET))
    )
    # 読むだけなので undo ブロックは作らない（中身の無い undo は履歴に積まれないが、包む理由も無い）
    result = tr.call(build_chunk(body), undo=None, timeout=timeout) or {}
    levels = result.get("levels") or {}
    out: dict[str, Any] = {
        name: _level(levels.get(name), 2 if name == "true_peak_dbtp" else 1)
        for name, _ in LOUDNESS_MODES
    }
    if spans:
        values = list(result.get("sections") or [])
        out["sections"] = [
            {
                "start": round(a - first, 2),
                "end": round(b - first, 2),
                "lufs_i": _level(values[i] if i < len(values) else None, 1),
            }
            for i, (a, b) in enumerate(spans)
        ]
    return out


# --------------------------------------------------------------------------
# プロセス内の覚え書き
# --------------------------------------------------------------------------

_CACHE: OrderedDict[tuple[Any, ...], Any] = OrderedDict()


def clear_cache() -> None:
    _CACHE.clear()


def _file_key(path: str) -> tuple[str, int, int] | None:
    """ファイルを書き換えれば（サイズか更新日時が変われば）測り直す。見えないファイルは覚えない。"""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return os.path.normcase(os.path.abspath(path)), st.st_size, st.st_mtime_ns


def _cache_get(key: tuple[Any, ...] | None) -> Any:
    if key is None or key not in _CACHE:
        return None
    _CACHE.move_to_end(key)
    return copy.deepcopy(_CACHE[key])


def _cache_put(key: tuple[Any, ...] | None, value: Any) -> None:
    if key is None:
        return
    _CACHE[key] = copy.deepcopy(value)
    _CACHE.move_to_end(key)
    while len(_CACHE) > CACHE_SIZE:
        _CACHE.popitem(last=False)


# --------------------------------------------------------------------------
# 1 つのソースを測る
# --------------------------------------------------------------------------


def _features(
    path: str, first: float, last: float, wanted: list[str], fkey: Any
) -> dict[str, tuple[str, Any]]:
    """帯域・テンポ・キー。項目ごとに ("ok", 値) か ("skip", 理由)。"""
    from ..analysis.audio import AudioReadError, analyze_file

    window = (round(first, 6), round(last, 6))
    done: dict[str, tuple[str, Any]] = {}
    todo = []
    for name in wanted:
        hit = _cache_get(None if fkey is None else (fkey, window, name))
        if hit is None:
            todo.append(name)
        else:
            done[name] = hit
    if todo:
        try:
            result = analyze_file(path, start=first, stop=last, features=todo)
        except AudioReadError as exc:
            fresh = {name: ("skip", str(exc)) for name in todo}
        else:
            reasons = {s["measure"]: s["reason"] for s in result.get("skipped", [])}
            fresh = {
                name: ("skip", reasons[name]) if name in reasons else ("ok", result.get(name))
                for name in todo
            }
        for name, value in fresh.items():
            _cache_put(None if fkey is None else (fkey, window, name), value)
        done.update(fresh)
    return done


def _measure_one(
    tr: Transport,
    row: dict[str, Any],
    wanted: list[str],
    rng: tuple[float, float] | None,
    section_len: float | None,
    dependency: str | None,
    timeout: float | None,
) -> dict[str, Any]:
    path = str(row["file"])
    first, last, notes = _window(row, rng)
    whole = first <= 1e-9 and abs(last - float(row["length"])) <= 1e-6

    info: dict[str, Any] = {
        "file": path,
        "seconds": round(last - first, 3),
        "samplerate": int(row["samplerate"]),
        "channels": int(row["channels"]),
    }
    if row.get("item"):
        info["item"] = row["item"]
    if not whole:
        info["range"] = [round(first, 3), round(last, 3)]
    if notes:
        info["notes"] = notes

    out: dict[str, Any] = {"source": info}
    skipped: list[dict[str, str]] = []
    fkey = _file_key(path)

    if "loudness" in wanted:
        key = None if fkey is None else (fkey, round(first, 6), round(last, 6), section_len, "loudness")
        loud = _cache_get(key)
        if loud is None:
            loud = _loudness(tr, path, first, last, whole, section_len, timeout)
            _cache_put(key, loud)
        unmeasured = [name for name, _ in LOUDNESS_MODES if loud.get(name) is None]
        if len(unmeasured) == len(LOUDNESS_MODES):
            skipped.append({"measure": "loudness", "reason": f"{UNMEASURED}なので測れませんでした"})
        else:
            out["loudness"] = loud
            if unmeasured:
                # -80 dBFS の音は LUFS がゲートで落ち、トゥルーピークと M max だけ測れる（実測）
                skipped.append({
                    "measure": "loudness",
                    "reason": f"{', '.join(unmeasured)} は{UNMEASURED}なので測れませんでした（null）",
                })

    audio = [m for m in wanted if m in AUDIO_MEASURES]
    if audio and dependency is not None:
        skipped.extend({"measure": m, "reason": dependency} for m in audio)
    elif audio:
        for name, (status, value) in _features(path, first, last, audio, fkey).items():
            if status == "ok" and value is not None:
                out[name] = value
            else:
                skipped.append({"measure": name, "reason": str(value)})

    # 項目の順序を揃える（source / loudness / spectrum / tempo / key / skipped）
    ordered = {"source": out["source"]}
    for name in MEASURES:
        if name in out:
            ordered[name] = out[name]
    ordered["skipped"] = skipped
    return ordered


def _measured_anything(side: dict[str, Any]) -> bool:
    loud = side.get("loudness") or {}
    if any(loud.get(name) is not None for name, _ in LOUDNESS_MODES):
        return True
    return any(name in side for name in AUDIO_MEASURES)


# --------------------------------------------------------------------------
# 差分
# --------------------------------------------------------------------------


def _diff(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """``a − b``。**表示した値どうしで引く**ので、LLM が読む数字と食い違わない。"""
    d: dict[str, Any] = {}
    la, lb = a.get("loudness") or {}, b.get("loudness") or {}
    for name, digits in (("lufs_i", 1), ("true_peak_dbtp", 2)):
        if la.get(name) is not None and lb.get(name) is not None:
            d[name] = round(la[name] - lb[name], digits)

    sa, sb = a.get("spectrum"), b.get("spectrum")
    if sa and sb:
        d["bands_db"] = {
            name: round(sa["bands_db"][name] - sb["bands_db"][name], 1) for name in sa["bands_db"]
        }
        if sa.get("tilt_db_per_oct") is not None and sb.get("tilt_db_per_oct") is not None:
            d["tilt_db_per_oct"] = round(sa["tilt_db_per_oct"] - sb["tilt_db_per_oct"], 2)

    if a.get("tempo") and b.get("tempo"):
        d["tempo_match"] = tempos_match(a["tempo"], b["tempo"])
    if a.get("key") and b.get("key"):
        d["key_match"] = key_relation(a["key"]["candidates"][0]["key"], b["key"]["candidates"][0]["key"])
    return d


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------


def analyze_audio(
    tr: Transport,
    source: str,
    *,
    compare: str | None = None,
    measure: Sequence[str] | str | None = None,
    range: Any = None,  # noqa: A002 - LLM から見える名前を優先
    sections: Any = None,
    timeout: float | None = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """音声を測る。読むだけ（undo ブロックを作らない）。

    ``compare`` が無ければ 1 つぶんの結果、あれば ``{"source", "compare", "diff"}``。
    ``range`` は ``source`` 側だけに当てる（参考曲の区間は合わせない）。
    """
    wanted = _measures(measure)
    specs = [_source_spec(source, "source")]
    if compare is not None:
        specs.append(_source_spec(compare, "compare"))
    rng = parse_range(range)
    section_len = _section_seconds(sections)
    if section_len is not None and "loudness" not in wanted:
        raise ValueError("sections は区間ごとのラウドネスです。measure に loudness を含めてください")

    dependency = missing_dependency() if any(m in AUDIO_MEASURES for m in wanted) else None

    rows = _resolve(tr, specs)
    sides = [
        _measure_one(
            tr, row, wanted, rng if i == 0 else None, section_len, dependency, timeout
        )
        for i, row in enumerate(rows)
    ]

    if not any(_measured_anything(side) for side in sides):
        reasons = sorted({s["reason"] for side in sides for s in side["skipped"]})
        raise ValueError("何も測れませんでした。" + " / ".join(reasons))

    if len(sides) == 1:
        return sides[0]
    return {"source": sides[0], "compare": sides[1], "diff": _diff(sides[0], sides[1])}
