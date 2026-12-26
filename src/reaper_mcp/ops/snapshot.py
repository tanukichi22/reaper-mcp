"""L1 ops: スナップショット。

プロジェクトの今の状態（各トラックのチャンク・テンポ・マーカー）に名前を付けてファイルに残し、
あとで今と比べたり、全部または一部（トラック単位・種類単位）を戻したりする。

役割の分け方:

- **Lua** は取る（チャンクと、表示値でしか取れない FX のパラメータ）と、戻す（1 往復・1 undo）だけ
- **Python** はチャンクの差し替え（``core/rppchunk``）・差分・ファイルの読み書き

REAPER 7.80 実機で確かめた前提:

- undo ブロックの中の ``SetTrackStateChunk`` は Ctrl+Z 1 回で戻る。作り直したトラックは
  チャンクの ``TRACKID`` の GUID のまま戻る
- 32MB の文字列も 1 往復 0.5 秒で返せる。それでも 1 往復ぶんの上限は持つ
- 同じ IGUID のアイテムを別のトラックに入れても REAPER は**重複のまま受け付ける**。
  GUID は Python で振り直す
- ``AUXRECV`` の先頭は送り元の**トラック番号**。並べ替え・作り直しでずれるので、
  Python は GUID の印にして送り、Lua が並びを決めた後に番号へ戻す
"""

from __future__ import annotations

import copy
import datetime as _dt
import gzip
import json
import os
import secrets
from pathlib import Path
from typing import Any

from ..core import rppchunk as rpp
from ..core.luagen import build_chunk, lua_literal
from ..transport.base import Transport

__all__ = [
    "snapshot",
    "restore_snapshot",
    "ACTIONS",
    "PART_NAMES",
    "AUTO_KEEP",
    "LIST_LIMIT",
    "DIFF_LIMIT",
    "diff_states",
]

ACTIONS = ("save", "list", "compare", "delete")
#: restore_snapshot の parts。トラックの部分 + プロジェクト全体の部分
TRACK_PARTS = ("mix", "fx", "sends", "items", "automation")
PROJECT_PARTS = ("tempo", "markers")
PART_NAMES = TRACK_PARTS + PROJECT_PARTS

AUTO_KEEP = 30
LIST_LIMIT = 50
DIFF_LIMIT = 50
#: 1 往復で返すチャンクの合計の上限（文字数）。32MB で 0.5 秒なので余裕を見る
CHUNK_BUDGET = 16 * 1024 * 1024
#: FX 1 つあたりの、要約に残すパラメータの数
PARAM_LIMIT = 512

MASTER = "MASTER"

# --------------------------------------------------------------------------- Lua


_DIGEST_LUA = r"""
local SNAP_PARAM_LIMIT = %(param_limit)d

local function snap_fx(tr)
  local out = arr({})
  for f = 0, _R.TrackFX_GetCount(tr) - 1 do
    local params, seen = {}, {}
    local n = _R.TrackFX_GetNumParams(tr, f)
    local m = math.min(n, SNAP_PARAM_LIMIT)
    for p = 0, m - 1 do
      local _, pn = _R.TrackFX_GetParamName(tr, f, p, "")
      local _, v = _R.TrackFX_GetFormattedParamValue(tr, f, p, "")
      local key = pn or tostring(p)
      if seen[key] then key = key .. "#" .. p end
      seen[key] = true
      params[key] = v or ""
    end
    local row = { guid = fx_guid(tr, f), name = fx_name(tr, f),
                  bypass = not _R.TrackFX_GetEnabled(tr, f),
                  offline = _R.TrackFX_GetOffline(tr, f) and true or false,
                  params = params }
    if n > m then row.params_truncated = true end
    -- 読むたびに中身が変わるプラグイン（Kontakt など）。
    -- 2 回続けて読んで違えば、中身のハッシュでは「変わったか」を判断できない
    local ok1, s1 = _R.TrackFX_GetNamedConfigParm(tr, f, "vst_chunk")
    if ok1 then
      local ok2, s2 = _R.TrackFX_GetNamedConfigParm(tr, f, "vst_chunk")
      if ok2 and s1 ~= s2 then row.state_volatile = true end
    end
    out[#out + 1] = row
  end
  return out
end

local function snap_sends(tr)
  local out = arr({})
  for i = 0, _R.GetTrackNumSends(tr, 0) - 1 do
    local s = send_summary(tr, i)
    s.dest_guid = track_guid(_R.GetTrackSendInfo_Value(tr, 0, i, "P_DESTTRACK"))
    out[#out + 1] = s
  end
  return out
end

local function snap_items(tr)
  local out = arr({})
  for k = 0, _R.CountTrackMediaItems(tr) - 1 do
    local row = item_row(tr, _R.GetTrackMediaItem(tr, k), k)
    row.track = nil
    row.index = nil
    out[#out + 1] = row
  end
  return out
end

local function snap_track(tr, idx, master, budget)
  local row = {
    guid = track_guid(tr), index = idx, master = master,
    name = master and "%(master)s" or track_name(tr),
    volume_db = vol2db(_R.GetMediaTrackInfo_Value(tr, "D_VOL")),
    pan = _R.GetMediaTrackInfo_Value(tr, "D_PAN"),
    mute = _R.GetMediaTrackInfo_Value(tr, "B_MUTE") > 0.5,
    solo = _R.GetMediaTrackInfo_Value(tr, "I_SOLO") > 0,
    folder_depth = master and 0 or _R.GetMediaTrackInfo_Value(tr, "I_FOLDERDEPTH"),
    fx = snap_fx(tr),
    sends = master and arr({}) or snap_sends(tr),
    items = master and arr({}) or snap_items(tr),
  }
  local _, chunk = _R.GetTrackStateChunk(tr, "", false)
  if budget.used == 0 or budget.used + #chunk <= budget.limit then
    row.chunk = chunk
    budget.used = budget.used + #chunk
  else
    row.chunk_pending = true
  end
  return row
end

local function snap_tempo()
  local markers = arr({})
  for i = 0, _R.CountTempoTimeSigMarkers(0) - 1 do
    local ok, timepos, _, _, bpm, num, den, linear = _R.GetTempoTimeSigMarker(0, i)
    if ok then
      markers[#markers + 1] = { time = timepos, bpm = bpm, num = num, den = den,
                                linear = linear and true or false }
    end
  end
  local num, den, bpm = _R.TimeMap_GetTimeSigAtTime(0, 0)
  return { markers = markers, base = { num = num, den = den, bpm = bpm } }
end

local function snap_markers()
  local out = arr({})
  local i = 0
  while i < 100000 do
    local ok, isrgn, pos, rgnend, name, number, color = _R.EnumProjectMarkers3(0, i)
    if not ok or ok == 0 then break end
    out[#out + 1] = { region = isrgn and true or false, position = pos,
                      end_position = isrgn and rgnend or nil,
                      name = name or "", number = number, color = color or 0 }
    i = i + 1
  end
  return out
end
""" % {"param_limit": PARAM_LIMIT, "master": MASTER}


def _capture_lua(budget: int) -> str:
    return "\n".join(
        [
            _DIGEST_LUA,
            f"local budget = {{ used = 0, limit = {int(budget)} }}",
            "local tracks = arr({})",
            "for i = 0, _R.CountTracks(0) - 1 do",
            "  tracks[#tracks + 1] = snap_track(_R.GetTrack(0, i), i, false, budget)",
            "end",
            "tracks[#tracks + 1] = snap_track(_R.GetMasterTrack(0), -1, true, budget)",
            'local _, file = _R.EnumProjects(-1, "")',
            "return { tracks = tracks, tempo = snap_tempo(), markers = snap_markers(),",
            "  project = { file = file or '', resource = _R.GetResourcePath() } }",
        ]
    )


def _chunks_lua(guids: list[str], budget: int) -> str:
    return "\n".join(
        [
            f"local want = {lua_literal(guids)}",
            f"local used, limit = 0, {int(budget)}",
            "local out = {}",
            "local by = {}",
            "for i = 0, _R.CountTracks(0) - 1 do",
            "  local t = _R.GetTrack(0, i)",
            "  by[track_guid(t)] = t",
            "end",
            "local m = _R.GetMasterTrack(0)",
            "by[track_guid(m)] = m",
            "for _, g in ipairs(want) do",
            "  local t = by[g]",
            "  if t ~= nil then",
            '    local _, c = _R.GetTrackStateChunk(t, "", false)',
            "    if used > 0 and used + #c > limit then break end",
            "    out[g] = c",
            "    used = used + #c",
            "  end",
            "end",
            "return { chunks = out }",
        ]
    )


def _capture(tr: Transport, budget: int = CHUNK_BUDGET) -> dict[str, Any]:
    """今のプロジェクトを取る。大きいチャンクは往復を分けて取る。"""
    state = tr.call(build_chunk(_capture_lua(budget)), undo=None, timeout=120.0)
    state = {k: v for k, v in state.items() if not k.startswith("_")}
    pending = [t["guid"] for t in state["tracks"] if t.get("chunk_pending")]
    while pending:
        got = tr.call(build_chunk(_chunks_lua(pending, budget)), undo=None, timeout=120.0)
        chunks = got.get("chunks") or {}
        if not chunks:
            raise ValueError("トラックのチャンクを取れませんでした: " + ", ".join(pending))
        for t in state["tracks"]:
            if t["guid"] in chunks:
                t["chunk"] = chunks[t["guid"]]
                t.pop("chunk_pending", None)
        pending = [g for g in pending if g not in chunks]
    for t in state["tracks"]:
        _add_hashes(t)
        if t.get("master"):
            # マスターの GUID はプロジェクトごとに違いうる。どのプロジェクトでも同じキーで突き合わせる
            t["guid"] = MASTER
    return state


# --------------------------------------------------------------------------- 要約


def _skip_guid_lines(line: str) -> bool:
    return rpp.key_of(line) in {"GUID", "IGUID", "EGUID", "FXID", "POOLEDEVTS", "IID"}


def _add_hashes(track: dict[str, Any]) -> None:
    """チャンクから、表示値では見えない差（プラグインの中身・MIDI・エンベロープ）のハッシュを足す。"""
    try:
        chunk = rpp.parse(track["chunk"])
    except rpp.ChunkError:
        return
    plugins = rpp.fx_plugin_blocks(chunk)
    for i, fx in enumerate(track.get("fx") or []):
        if fx.get("state_volatile"):
            continue  # 毎回違うハッシュになるので持たない
        if i < len(plugins):
            # プラグイン本体のブロックの最終行は「プリセット名」。中身ではないので数えない
            body = plugins[i].children[:-1] if plugins[i].children else []
            fx["state_hash"] = rpp.content_hash(body)
    midi: dict[str, str] = {}
    for block in rpp.item_blocks(chunk):
        guid = rpp.item_guid(block)
        for c in block.children:
            if isinstance(c, rpp.Block) and c.tag == "SOURCE" and "MIDI" in c.head:
                midi[guid or ""] = rpp.content_hash(c.children, skip=_skip_guid_lines)
    for item in track.get("items") or []:
        if item.get("guid") in midi:
            item["midi_hash"] = midi[item["guid"]]
    track["envelopes"] = {
        b.tag: rpp.content_hash(b.children, skip=_skip_guid_lines)
        for b in rpp.automation_blocks(chunk)
    }


def _order(state: dict[str, Any]) -> list[str]:
    rows = [t for t in state["tracks"] if not t.get("master")]
    return [t["guid"] for t in sorted(rows, key=lambda t: t["index"])]


def _by_guid(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {t["guid"]: t for t in state["tracks"]}


def _label(t: dict[str, Any]) -> str:
    return "Master" if t.get("master") else (t.get("name") or f"(無名 {t.get('index')})")


# --------------------------------------------------------------------------- 置き場所


def _store_dir(project: dict[str, Any]) -> tuple[Path, str | None]:
    """保存済みならプロジェクトのフォルダ、未保存ならリソースフォルダ。"""
    file = str(project.get("file") or "")
    if file:
        p = Path(file)
        return p.parent / ".reaper-mcp" / "snapshots" / p.stem, None
    resource = str(project.get("resource") or "")
    if not resource:
        raise ValueError("REAPER のリソースフォルダが分かりません")
    return (
        Path(resource) / "reaper-mcp" / "snapshots" / "_unsaved",
        "プロジェクトが保存されていないので、スナップショットは REAPER のリソースフォルダに置きました。"
        "プロジェクトを保存すると別の置き場所になり、ここのものは list に出なくなります",
    )


def _tmp_dir(store: Path) -> Path:
    # <プロジェクト>/.reaper-mcp/snapshots/<名前>/ → <プロジェクト>/.reaper-mcp/tmp/
    return store.parent.parent / "tmp"


def _read_index(store: Path) -> list[dict[str, Any]]:
    path = store / "index.json"
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = data.get("snapshots") if isinstance(data, dict) else None
    return [r for r in rows or [] if isinstance(r, dict) and r.get("id")]


def _write_index(store: Path, rows: list[dict[str, Any]]) -> None:
    store.mkdir(parents=True, exist_ok=True)
    tmp = store / "index.json.part"
    tmp.write_text(
        json.dumps({"snapshots": rows}, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    os.replace(tmp, store / "index.json")


def _file_of(store: Path, sid: str) -> Path:
    return store / f"{sid}.json.gz"


def _write_doc(store: Path, doc: dict[str, Any]) -> int:
    store.mkdir(parents=True, exist_ok=True)
    path = _file_of(store, doc["meta"]["id"])
    tmp = path.with_suffix(".part")
    raw = json.dumps(doc, ensure_ascii=False).encode("utf-8")
    with gzip.open(tmp, "wb", compresslevel=6) as f:
        f.write(raw)
    os.replace(tmp, path)
    return path.stat().st_size


def _read_doc(store: Path, sid: str) -> dict[str, Any]:
    path = _file_of(store, sid)
    try:
        with gzip.open(path, "rb") as f:
            return json.loads(f.read().decode("utf-8"))
    except FileNotFoundError:
        raise ValueError(f"スナップショットのファイルがありません: {path}") from None
    except (OSError, ValueError) as exc:
        raise ValueError(f"スナップショットのファイルを読めません: {path}（{exc}）") from None


def _new_id(now: _dt.datetime) -> str:
    return f"s-{now:%Y%m%d-%H%M%S}-{secrets.token_hex(2)[:3]}"


def _find(rows: list[dict[str, Any]], ref: Any, what: str) -> dict[str, Any]:
    if not isinstance(ref, str) or not ref.strip():
        raise ValueError(f"{what} にスナップショットの id か名前を指定してください")
    ref = ref.strip()
    for r in rows:
        if r["id"] == ref:
            return r
    hits = [r for r in rows if (r.get("name") or "").lower() == ref.lower()]
    if len(hits) == 1:
        return hits[0]
    names = ", ".join(
        f"{r.get('name') or '(名前なし)'} [{r['id']}]" for r in rows[:LIST_LIMIT]
    ) or "（ありません）"
    raise ValueError(f"スナップショット {ref!r} がありません。あるのは: {names}")


# --------------------------------------------------------------------------- 計測


def _measure_spec(measure: Any) -> dict[str, Any] | None:
    if measure is False or measure is None:
        return None
    if measure is True:
        return {"range": None, "tracks": None}
    if isinstance(measure, dict):
        unknown = set(measure) - {"range", "tracks"}
        if unknown:
            raise ValueError(f"measure の知らないキー: {sorted(unknown)}（range / tracks）")
        rng = measure.get("range")
        if rng is not None and (not isinstance(rng, (list, tuple)) or len(rng) != 2):
            raise ValueError('measure.range は ["bar 17", "bar 25"] のように [開始, 終了] で指定してください')
        tracks = measure.get("tracks")
        if tracks is not None and not isinstance(tracks, (list, tuple, str, int)):
            raise ValueError("measure.tracks はトラック名の配列で指定してください")
        if isinstance(tracks, (str, int)):
            tracks = [tracks]
        return {"range": list(rng) if rng is not None else None,
                "tracks": list(tracks) if tracks is not None else None}
    raise ValueError('measure は true か {"range": [...], "tracks": [...]} で指定してください')


def _measure_now(tr: Transport, spec: dict[str, Any], tmp: Path, sid: str) -> dict[str, Any]:
    from . import analyze as analyze_ops
    from . import render as render_ops

    wanted = ["loudness", "spectrum"]

    def one(path: str) -> dict[str, Any]:
        try:
            got = analyze_ops.analyze_audio(tr, path, measure=wanted)
        except ValueError as exc:
            return {"skipped": [{"measure": "loudness", "reason": str(exc)}]}
        got.pop("source", None)
        return got

    bounds = spec["range"] if spec["range"] is not None else "project"
    tmp.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    try:
        mix = render_ops.render(tr, str(tmp / f"{sid}-mix.wav"), bounds=bounds, overwrite=True)
        written.append(mix["file"])
        out: dict[str, Any] = {"range": spec["range"], "tracks": spec["tracks"], "master": one(mix["file"])}
        if mix.get("warnings"):
            out["warnings"] = mix["warnings"]
        if spec["tracks"]:
            stems = render_ops.render(
                tr, str(tmp / f"{sid}-stems"), stems=spec["tracks"], bounds=bounds, overwrite=True
            )
            out["stems"] = {}
            for f in stems["files"]:
                written.append(f["file"])
                out["stems"][f["track"]] = one(f["file"])
        return out
    finally:
        # 音声は残さない（数字だけ）。消せなくても失敗にはしない
        for path in written:
            try:
                Path(path).unlink()
            except OSError:
                pass
        stem_dir = tmp / f"{sid}-stems"
        try:
            stem_dir.rmdir()
        except OSError:
            pass


def _measure_diff(a: dict[str, Any] | None, b: dict[str, Any] | None) -> Any:
    from . import analyze as analyze_ops

    if not a or not b:
        return None
    if a.get("range") != b.get("range") or a.get("tracks") != b.get("tracks"):
        return {
            "measure_mismatch": "測った範囲か対象のトラックが違うので比べられません"
            f"（{a.get('range') or 'project'} / {a.get('tracks') or 'master'} と "
            f"{b.get('range') or 'project'} / {b.get('tracks') or 'master'}）"
        }
    out: dict[str, Any] = {"master": analyze_ops._diff(b.get("master") or {}, a.get("master") or {})}
    stems_a, stems_b = a.get("stems") or {}, b.get("stems") or {}
    if stems_a or stems_b:
        out["stems"] = {
            name: analyze_ops._diff(stems_b[name], stems_a[name])
            for name in stems_a
            if name in stems_b
        }
    return out


# --------------------------------------------------------------------------- 差分


def _r(v: Any, digits: int) -> Any:
    return round(float(v), digits) if isinstance(v, (int, float)) and not isinstance(v, bool) else v


def _pair(a: Any, b: Any, digits: int | None = None) -> list[Any] | None:
    if digits is not None:
        a, b = _r(a, digits), _r(b, digits)
    return None if a == b else [a, b]


class _Capped:
    """節ごとに DIFF_LIMIT 件で切り、残りの数を truncated に積む。"""

    def __init__(self) -> None:
        self.truncated: dict[str, int] = {}

    def cap(self, key: str, rows: list[Any]) -> list[Any]:
        if len(rows) > DIFF_LIMIT:
            self.truncated[key] = self.truncated.get(key, 0) + len(rows) - DIFF_LIMIT
            return rows[:DIFF_LIMIT]
        return rows


def _diff_fx(a: list[dict[str, Any]], b: list[dict[str, Any]], capped: _Capped) -> dict[str, Any]:
    by_a = {f.get("guid") or f"#{i}": f for i, f in enumerate(a)}
    by_b = {f.get("guid") or f"#{i}": f for i, f in enumerate(b)}
    out: dict[str, Any] = {
        "added": [f["name"] for k, f in by_b.items() if k not in by_a],
        "removed": [f["name"] for k, f in by_a.items() if k not in by_b],
        "bypass": [],
        "params": [],
        "state_only": [],
        "state_unchecked": [],
    }
    for k, fa in by_a.items():
        fb = by_b.get(k)
        if fb is None:
            continue
        if bool(fa.get("bypass")) != bool(fb.get("bypass")) or bool(fa.get("offline")) != bool(
            fb.get("offline")
        ):
            out["bypass"].append(
                {"fx": fb["name"], "bypass": [bool(fa.get("bypass")), bool(fb.get("bypass"))],
                 **({"offline": [bool(fa.get("offline")), bool(fb.get("offline"))]}
                    if bool(fa.get("offline")) != bool(fb.get("offline")) else {})}
            )
        pa = fa.get("params") or {}
        pb = fb.get("params") or {}
        if isinstance(pa, list):
            pa = {}
        if isinstance(pb, list):
            pb = {}
        changed = [
            {"fx": fb["name"], "param": name, "from": pa.get(name), "to": pb.get(name)}
            for name in list(pa) + [n for n in pb if n not in pa]
            if pa.get(name) != pb.get(name)
        ]
        out["params"].extend(changed)
        if not changed and (fa.get("state_volatile") or fb.get("state_volatile")):
            out["state_unchecked"].append(fb["name"])
        elif (
            not changed
            and fa.get("state_hash")
            and fb.get("state_hash")
            and fa["state_hash"] != fb["state_hash"]
        ):
            out["state_only"].append(fb["name"])
    out["params"] = capped.cap("fx.params", out["params"])
    return {k: v for k, v in out.items() if v}


def _split_unchecked(row: dict[str, Any]) -> list[str]:
    """``state_unchecked`` は差ではない（比べられなかった）ので、トラックの差から外して返す。"""
    fx = row.get("fx")
    if not fx or "state_unchecked" not in fx:
        return []
    names = fx.pop("state_unchecked")
    if not fx:
        del row["fx"]
    return names


def _diff_sends(
    a: list[dict[str, Any]], b: list[dict[str, Any]], names: dict[str, str]
) -> dict[str, Any]:
    by_a = {s.get("dest_guid"): s for s in a}
    by_b = {s.get("dest_guid"): s for s in b}
    out: dict[str, Any] = {
        "added": [names.get(g, s.get("dest")) for g, s in by_b.items() if g not in by_a],
        "removed": [names.get(g, s.get("dest")) for g, s in by_a.items() if g not in by_b],
        "changed": [],
    }
    for g, sa in by_a.items():
        sb = by_b.get(g)
        if sb is None:
            continue
        row: dict[str, Any] = {}
        for key, digits in (("volume_db", 1), ("pan", 2), ("mode", None), ("dest_channels", None),
                            ("source_channels", None), ("midi_only", None)):
            if key == "source_channels" and (key not in sa or key not in sb):
                continue  # この項目が無い頃のスナップショットと比べても、差にしない
            p = _pair(sa.get(key), sb.get(key), digits)
            if p is not None:
                row[key] = p
        if row:
            out["changed"].append({"dest": names.get(g, sb.get("dest")), **row})
    return {k: v for k, v in out.items() if v}


def _diff_items(a: list[dict[str, Any]], b: list[dict[str, Any]], capped: _Capped) -> dict[str, Any]:
    by_a = {i.get("guid"): i for i in a}
    by_b = {i.get("guid"): i for i in b}
    moved, midi, other = [], [], []
    for g, ia in by_a.items():
        ib = by_b.get(g)
        if ib is None:
            continue
        pos = _pair(ia.get("position"), ib.get("position"), 3)
        length = _pair(ia.get("length"), ib.get("length"), 3)
        if pos or length:
            row = {"item": ib.get("name") or g, "guid": g}
            if pos:
                row["position"] = [ia.get("position_mbt"), ib.get("position_mbt")]
            if length:
                row["length"] = length
            moved.append(row)
        if ia.get("midi_hash") != ib.get("midi_hash"):
            midi.append(ib.get("name") or g)
        keys = (set(ia) | set(ib)) - {
            "position", "position_mbt", "length", "end_mbt", "midi_hash", "guid", "selected",
        }
        if ia.get("take_count") == ib.get("take_count") and ("takes" in ia) != ("takes" in ib):
            keys.discard("takes")  # テイクの一覧が無い頃のスナップショットと比べても、差にしない
        changed = {k: [ia.get(k), ib.get(k)] for k in sorted(keys) if _r(ia.get(k), 3) != _r(ib.get(k), 3)}
        if changed:
            other.append({"item": ib.get("name") or g, "guid": g, **changed})
    out = {
        "added": sum(1 for g in by_b if g not in by_a),
        "removed": sum(1 for g in by_a if g not in by_b),
        "moved": capped.cap("items.moved", moved),
        "midi_changed": capped.cap("items.midi_changed", midi),
        "changed": capped.cap("items.changed", other),
    }
    return {k: v for k, v in out.items() if v}


def _diff_track(
    a: dict[str, Any], b: dict[str, Any], names: dict[str, str], capped: _Capped
) -> dict[str, Any]:
    row: dict[str, Any] = {}
    for key, digits in (("volume_db", 1), ("pan", 2), ("mute", None), ("solo", None),
                        ("folder_depth", None)):
        p = _pair(a.get(key), b.get(key), digits)
        if p is not None:
            row[key] = p
    fx = _diff_fx(a.get("fx") or [], b.get("fx") or [], capped)
    if fx:
        row["fx"] = fx
    sends = _diff_sends(a.get("sends") or [], b.get("sends") or [], names)
    if sends:
        row["sends"] = sends
    items = _diff_items(a.get("items") or [], b.get("items") or [], capped)
    if items:
        row["items"] = items
    ea, eb = a.get("envelopes") or {}, b.get("envelopes") or {}
    env = sorted(k for k in set(ea) | set(eb) if ea.get(k) != eb.get(k))
    if env:
        row["envelopes"] = {"changed": env}
    return row


def _tempo_rows(tempo: dict[str, Any] | None) -> list[Any]:
    if not tempo:
        return []
    rows = [
        [round(m["time"], 6), round(m["bpm"], 4), m.get("num"), m.get("den"), bool(m.get("linear"))]
        for m in tempo.get("markers") or []
    ]
    base = tempo.get("base") or {}
    return [[round(base.get("bpm") or 0, 4), base.get("num"), base.get("den")], rows]


def _diff_markers(a: list[dict[str, Any]], b: list[dict[str, Any]]) -> dict[str, Any] | None:
    def key(m: dict[str, Any]) -> tuple[bool, int]:
        return (bool(m.get("region")), int(m.get("number") or 0))

    by_a = {key(m): m for m in a}
    by_b = {key(m): m for m in b}

    def show(m: dict[str, Any]) -> dict[str, Any]:
        return {"number": m.get("number"), "name": m.get("name"), "region": bool(m.get("region"))}

    changed = []
    for k, ma in by_a.items():
        mb = by_b.get(k)
        if mb is None:
            continue
        row = {}
        for field, digits in (("name", None), ("position", 3), ("end_position", 3)):
            p = _pair(ma.get(field), mb.get(field), digits)
            if p is not None:
                row[field] = p
        if row:
            changed.append({**show(mb), **row})
    out = {
        "added": [show(m) for k, m in by_b.items() if k not in by_a],
        "removed": [show(m) for k, m in by_a.items() if k not in by_b],
        "changed": changed,
    }
    out = {k: v for k, v in out.items() if v}
    return out or None


def diff_states(
    a: dict[str, Any], b: dict[str, Any], only: set[str] | None = None
) -> dict[str, Any]:
    """``a`` から ``b`` への差。``only`` は比べるトラックの GUID（None なら全部）。"""
    capped = _Capped()
    ta, tb = _by_guid(a), _by_guid(b)
    names = {g: _label(t) for g, t in {**ta, **tb}.items()}

    def wanted(g: str) -> bool:
        return only is None or g in only

    tracks = {
        "added": [_label(tb[g]) for g in tb if g not in ta and wanted(g)],
        "removed": [_label(ta[g]) for g in ta if g not in tb and wanted(g)],
        "renamed": [
            {"from": ta[g]["name"], "to": tb[g]["name"]}
            for g in ta
            if g in tb and wanted(g) and not ta[g].get("master") and ta[g]["name"] != tb[g]["name"]
        ],
        "reordered": [g for g in _order(a) if g in tb] != [g for g in _order(b) if g in ta],
    }
    changes = []
    unchecked: list[dict[str, Any]] = []
    # マスターは最後に。トラックは a の並び
    for g in [*_order(a), *(t["guid"] for t in a["tracks"] if t.get("master"))]:
        if g not in tb or not wanted(g):
            continue
        row = _diff_track(ta[g], tb[g], names, capped)
        unchecked.extend({"track": _label(tb[g]), "fx": n} for n in _split_unchecked(row))
        if row:
            changes.append({"track": _label(tb[g]), "guid": g, **row})
    out: dict[str, Any] = {
        "tracks": tracks,
        "changes": capped.cap("changes", changes),
        "tempo": None,
        "markers": None,
    }
    if only is None:
        if _tempo_rows(a.get("tempo")) != _tempo_rows(b.get("tempo")):
            out["tempo"] = {"from": a.get("tempo"), "to": b.get("tempo")}
        out["markers"] = _diff_markers(a.get("markers") or [], b.get("markers") or [])
    if unchecked:
        out["unchecked_fx"] = unchecked
    out["truncated"] = capped.truncated
    return out


# --------------------------------------------------------------------------- トラックの指定


def _resolve_tracks(spec: Any, states: list[dict[str, Any]]) -> set[str]:
    """名前（完全一致 → 部分一致）/ guid / index（そのスナップショットの並び）で GUID を引く。"""
    specs = spec if isinstance(spec, (list, tuple)) else [spec]
    if not specs:
        raise ValueError("tracks が空の配列です")
    rows: dict[str, dict[str, Any]] = {}
    for st in states:
        for t in st["tracks"]:
            rows.setdefault(t["guid"], t)
    out: set[str] = set()
    for s in specs:
        if isinstance(s, bool) or not isinstance(s, (str, int)):
            raise TypeError("tracks はトラック名 / guid / index、またはその配列で指定してください")
        if isinstance(s, int):
            hits = [g for g, t in rows.items() if t.get("index") == s and not t.get("master")]
        elif s.strip().startswith("{"):
            hits = [g for g in rows if g.upper() == s.strip().upper()]
        elif s.strip().lower() == "master":
            hits = [g for g, t in rows.items() if t.get("master")]
        else:
            low = s.strip().lower()
            hits = [g for g, t in rows.items() if (t.get("name") or "").lower() == low and not t.get("master")]
            if not hits:
                hits = [g for g, t in rows.items() if low in (t.get("name") or "").lower() and not t.get("master")]
        names = {(rows[g].get("name") or "") for g in hits}
        if not hits:
            raise ValueError(f"トラック {s!r} がスナップショットにも今のプロジェクトにもありません")
        if len(hits) > 1 and not (isinstance(s, str) and len(names) == 1 and len(set(hits)) == 1):
            cands = ", ".join(f"{rows[g].get('name')} {g}" for g in hits)
            raise ValueError(f"トラック {s!r} が複数に一致します: {cands}。guid で指定してください")
        out.add(hits[0])
    return out


# --------------------------------------------------------------------------- 入口: snapshot


def snapshot(
    tr: Transport,
    action: str,
    *,
    name: str | None = None,
    note: str | None = None,
    measure: Any = False,
    overwrite: bool = False,
    a: str | None = None,
    b: str | None = None,
    id: str | None = None,  # noqa: A002 - LLM から見える名前
    tracks: Any = None,
    allow_render: bool = True,
) -> dict[str, Any]:
    if action not in ACTIONS:
        raise ValueError(f"action は {' / '.join(ACTIONS)} のどれかです: {action!r}")
    if action == "save":
        return _save(tr, name=name, note=note, measure=measure, overwrite=overwrite,
                     allow_render=allow_render)
    if action == "list":
        return _list(tr)
    if action == "compare":
        return _compare(tr, a=a, b=b, tracks=tracks)
    return _delete(tr, id if id is not None else a)


def _project(tr: Transport) -> dict[str, Any]:
    got = tr.call(
        build_chunk(
            'local _, file = _R.EnumProjects(-1, "")\n'
            "return { file = file or '', resource = _R.GetResourcePath() }"
        ),
        undo=None,
    )
    return {"file": got.get("file") or "", "resource": got.get("resource") or ""}


def _meta_row(meta: dict[str, Any], size: int) -> dict[str, Any]:
    return {
        "id": meta["id"],
        "name": meta.get("name"),
        "note": meta.get("note"),
        "created": meta["created"],
        "auto": bool(meta.get("auto")),
        "tracks": meta.get("tracks"),
        "bytes": size,
        "measured": bool(meta.get("measured")),
    }


def _store(
    store: Path,
    state: dict[str, Any],
    *,
    name: str | None,
    note: str | None,
    auto: bool,
    measure: dict[str, Any] | None = None,
    sid: str | None = None,
) -> dict[str, Any]:
    now = _dt.datetime.now()
    sid = sid or _new_id(now)
    meta = {
        "id": sid,
        "name": name,
        "note": note,
        "created": now.isoformat(timespec="seconds"),
        "auto": auto,
        "tracks": sum(1 for t in state["tracks"] if not t.get("master")),
        "measured": measure is not None,
        "project": state.get("project", {}).get("file") or None,
        "format": 1,
    }
    doc = {
        "meta": meta,
        "tracks": state["tracks"],
        "tempo": state.get("tempo"),
        "markers": state.get("markers"),
        "measure": measure,
    }
    size = _write_doc(store, doc)
    rows = [r for r in _read_index(store) if r["id"] != sid]
    rows.insert(0, _meta_row(meta, size))
    # 自動のものは 30 個を超えたら古いものから消す。名前付きは消さない
    autos = [r for r in rows if r.get("auto")]
    for old in autos[AUTO_KEEP:]:
        try:
            _file_of(store, old["id"]).unlink()
        except OSError:
            pass
        rows.remove(old)
    _write_index(store, rows)
    return {"meta": meta, "bytes": size, "file": str(_file_of(store, sid))}


def _save(
    tr: Transport,
    *,
    name: str | None,
    note: str | None,
    measure: Any,
    overwrite: bool,
    allow_render: bool,
) -> dict[str, Any]:
    if name is not None and (not isinstance(name, str) or not name.strip()):
        raise ValueError("name は空でない文字列で指定してください")
    name = name.strip() if isinstance(name, str) else None
    spec = _measure_spec(measure)
    if spec is not None and not allow_render:
        # 書き出しの抜け道を作らない（analyze_audio と同じ理由）
        raise ValueError("--no-render で起動しているので measure は使えません（書き出しが要るため）")

    state = _capture(tr)
    store, warning = _store_dir(state["project"])
    rows = _read_index(store)
    replaced = None
    if name is not None:
        same = [r for r in rows if (r.get("name") or "").lower() == name.lower()]
        if same and not overwrite:
            raise ValueError(
                f"スナップショット {name!r} は既にあります（{same[0]['id']}、{same[0]['created']}）。"
                "上書きするなら overwrite=true を付けてください"
            )
        replaced = same[0]["id"] if same else None

    sid = _new_id(_dt.datetime.now())
    measured = _measure_now(tr, spec, _tmp_dir(store), sid) if spec is not None else None
    saved = _store(store, state, name=name, note=note, auto=False, measure=measured, sid=sid)
    if replaced:
        _remove(store, replaced)

    out: dict[str, Any] = {
        "id": saved["meta"]["id"],
        "name": name,
        "tracks": saved["meta"]["tracks"],
        "bytes": saved["bytes"],
        "media_not_included": True,
        "file": saved["file"],
    }
    if replaced:
        out["replaced"] = replaced
    if measured is not None:
        out["measure"] = {"master": _short_measure(measured.get("master"))}
        if measured.get("warnings"):
            out["measure"]["warnings"] = measured["warnings"]
        if measured.get("stems"):
            out["measure"]["stems"] = {k: _short_measure(v) for k, v in measured["stems"].items()}
    if warning:
        out["warning"] = warning
    return out


def _short_measure(m: dict[str, Any] | None) -> dict[str, Any] | None:
    if not m:
        return None
    loud = m.get("loudness") or {}
    out = {k: loud.get(k) for k in ("lufs_i", "true_peak_dbtp") if k in loud}
    if m.get("skipped"):
        out["skipped"] = m["skipped"]
    return out


def _list(tr: Transport) -> dict[str, Any]:
    store, warning = _store_dir(_project(tr))
    rows = _read_index(store)
    out: dict[str, Any] = {"snapshots": rows[:LIST_LIMIT], "count": len(rows), "dir": str(store)}
    if len(rows) > LIST_LIMIT:
        out["truncated"] = len(rows) - LIST_LIMIT
    if warning:
        out["warning"] = warning
    return out


def _remove(store: Path, sid: str) -> None:
    try:
        _file_of(store, sid).unlink()
    except FileNotFoundError:
        pass
    _write_index(store, [r for r in _read_index(store) if r["id"] != sid])


def _delete(tr: Transport, ref: Any) -> dict[str, Any]:
    store, _ = _store_dir(_project(tr))
    row = _find(_read_index(store), ref, "id")
    _remove(store, row["id"])
    return {"deleted": row["id"], "name": row.get("name")}


def _doc_state(doc: dict[str, Any]) -> dict[str, Any]:
    return {"tracks": doc["tracks"], "tempo": doc.get("tempo"), "markers": doc.get("markers")}


def _meta_out(meta: dict[str, Any]) -> dict[str, Any]:
    return {"id": meta["id"], "name": meta.get("name"), "created": meta["created"]}


def _compare(tr: Transport, *, a: Any, b: Any, tracks: Any) -> dict[str, Any]:
    if a is None:
        raise ValueError("compare には a（比べる元のスナップショット）が要ります")
    current = None
    if b is None or b == "current":
        current = _capture(tr)
        project = current["project"]
    else:
        project = _project(tr)
    store, _ = _store_dir(project)
    rows = _read_index(store)
    doc_a = _read_doc(store, _find(rows, a, "a")["id"])
    if current is not None:
        state_b = current
        b_out: Any = "current"
        measure_b = None
    else:
        doc_b = _read_doc(store, _find(rows, b, "b")["id"])
        state_b = _doc_state(doc_b)
        b_out = _meta_out(doc_b["meta"])
        measure_b = doc_b.get("measure")
    state_a = _doc_state(doc_a)
    only = _resolve_tracks(tracks, [state_a, state_b]) if tracks is not None else None
    out = {"a": _meta_out(doc_a["meta"]), "b": b_out, **diff_states(state_a, state_b, only)}
    if current is not None:
        out["measure"] = None
        if doc_a.get("measure"):
            out["measure_note"] = (
                "今の音は測っていません（compare は書き出さない）。"
                "音の前後を比べるには、今の状態でも save(measure=...) してから a と b を比べてください"
            )
    else:
        out["measure"] = _measure_diff(doc_a.get("measure"), measure_b)
    truncated = out.pop("truncated")
    out["truncated"] = truncated
    return out


# --------------------------------------------------------------------------- 入口: restore


_RESTORE_LUA = r"""
local plan = %(plan)s
local created, created_rev = {}, {}

local function find(g)
  if created[g] ~= nil then return created[g] end
  for i = 0, _R.CountTracks(0) - 1 do
    local t = _R.GetTrack(0, i)
    if track_guid(t) == g then return t end
  end
  return nil
end

local function logical_guid(t)
  return created_rev[t] or track_guid(t)
end

-- 1. テンポ（先に戻す。アイテムの位置は秒なので、テンポが変わっても動かない）
if plan.tempo ~= nil then
  for i = _R.CountTempoTimeSigMarkers(0) - 1, 0, -1 do _R.DeleteTempoTimeSigMarker(0, i) end
  if #plan.tempo.markers == 0 and plan.tempo.base ~= nil and plan.tempo.base.bpm ~= nil then
    _R.SetCurrentBPM(0, plan.tempo.base.bpm, false)
  end
  for _, m in ipairs(plan.tempo.markers) do
    _R.SetTempoTimeSigMarker(0, -1, m.time, -1, -1, m.bpm, m.num or 0, m.den or 0, m.linear and true or false)
  end
end

-- 2. スナップショットの後に足したトラックを消す（remove_extra）
for _, g in ipairs(plan.remove or {}) do
  local t = find(g)
  if t ~= nil then _R.DeleteTrack(t) end
end

-- 3. 無くなったトラックの入れ物を末尾に作る。中身（チャンク）は並べた後に入れる
for _, g in ipairs(plan.create or {}) do
  local n = _R.CountTracks(0)
  _R.InsertTrackAtIndex(n, false)
  local t = _R.GetTrack(0, n)
  created[g] = t
  created_rev[t] = g
end

-- 4. 並べる（選択は借りて返す。undo に乗らない）
if plan.order ~= nil then
  local sel = {}
  for i = 0, _R.CountTracks(0) - 1 do
    local t = _R.GetTrack(0, i)
    sel[#sel + 1] = { t, _R.IsTrackSelected(t) }
  end
  for want, g in ipairs(plan.order) do
    local t = find(g)
    if t ~= nil then
      local now = -1
      for i = 0, _R.CountTracks(0) - 1 do
        if _R.GetTrack(0, i) == t then now = i break end
      end
      if now ~= want - 1 then
        for i = 0, _R.CountTracks(0) - 1 do _R.SetTrackSelected(_R.GetTrack(0, i), false) end
        _R.SetTrackSelected(t, true)
        _R.ReorderSelectedTracks(want - 1, 0)
      end
    end
  end
  for _, e in ipairs(sel) do
    if _R.ValidatePtr2(0, e[1], "MediaTrack*") then _R.SetTrackSelected(e[1], e[2]) end
  end
  for _, t in pairs(created) do _R.SetTrackSelected(t, false) end
end

-- 5. センドの送り元（@{GUID}@）を、並べた後の番号に戻してチャンクを入れる
local index_of = {}
for i = 0, _R.CountTracks(0) - 1 do index_of[logical_guid(_R.GetTrack(0, i))] = i end
local function resolve(chunk)
  return (chunk:gsub("@(%%b{})@", function(g)
    local i = index_of[g]
    if i == nil then error("センドの送り元が見つかりません: " .. g, 0) end
    return tostring(i)
  end))
end
local done = 0
for _, e in ipairs(plan.set or {}) do
  local t = (e.master and _R.GetMasterTrack(0)) or find(e.guid)
  if t == nil then error("トラックが見つかりません: " .. e.guid, 0) end
  if not _R.SetTrackStateChunk(t, resolve(e.chunk), false) then
    error("トラックの状態を戻せませんでした: " .. (e.name or e.guid), 0)
  end
  done = done + 1
end

-- 6. マーカー・リージョン（全部消して入れ直す。番号もそのまま）
if plan.markers ~= nil then
  local guard = 0
  while guard < 100000 do
    local ok, isrgn, _, _, _, number = _R.EnumProjectMarkers3(0, 0)
    if not ok or ok == 0 then break end
    if not _R.DeleteProjectMarker(0, number, isrgn) then break end
    guard = guard + 1
  end
  for _, m in ipairs(plan.markers) do
    _R.AddProjectMarker2(0, m.region and true or false, m.position,
      m.end_position or m.position, m.name or "", m.number or -1, m.color or 0)
  end
end

_R.TrackList_AdjustWindows(false)
_R.UpdateArrange()
return { set = done, track_count = _R.CountTracks(0) }
"""


def _parts(parts: Any) -> list[str] | None:
    if parts is None:
        return None
    values = [parts] if isinstance(parts, str) else parts
    if not isinstance(values, (list, tuple)) or not values:
        raise ValueError(f"parts は {' / '.join(PART_NAMES)} の配列で指定してください")
    unknown = [p for p in values if p not in PART_NAMES]
    if unknown:
        raise ValueError(
            f"parts に知らない種類があります: {', '.join(map(str, unknown))}"
            f"（使えるのは {' / '.join(PART_NAMES)}）"
        )
    return [p for p in PART_NAMES if p in values]


#: parts ごとに、compare の差のどのキーがその部分で戻るか（rppchunk の _PARTS と対応）
_PART_DIFF_KEYS = {
    "mix": ("volume_db", "pan", "mute", "solo"),
    "fx": ("fx",),
    "sends": ("sends",),
    "items": ("items",),
    "automation": ("envelopes",),
}


def _limit_to_parts(diff: dict[str, Any], part_list: list[str] | None) -> dict[str, Any]:
    """dry_run の差を、``parts`` で実際に戻るものだけに絞る。

    ``parts`` を指定した復元は名前・フォルダ・並びを戻さない（チャンクのその部分だけを
    差し替え、並びは今のまま）。絞らずに返すと、戻らない差まで「戻る」と読めてしまう。
    """
    if part_list is None:
        return diff
    keys = {k for p in part_list for k in _PART_DIFF_KEYS.get(p, ())}
    changes = []
    for row in diff["changes"]:
        kept = {k: v for k, v in row.items() if k in keys}
        if kept:
            changes.append({"track": row["track"], "guid": row["guid"], **kept})
    tracks = dict(diff["tracks"])
    tracks["renamed"] = []
    tracks["reordered"] = False
    if "fx" not in part_list:
        diff = {k: v for k, v in diff.items() if k != "unchecked_fx"}
    return {
        **diff,
        "tracks": tracks,
        "changes": changes,
        "tempo": diff["tempo"] if "tempo" in part_list else None,
        "markers": diff["markers"] if "markers" in part_list else None,
    }


def _volatile_fx(cur: dict[str, Any], snap: dict[str, Any] | None) -> dict[int, str]:
    """中身を比べられないプラグインの {FX チェーンの番号: 名前}。今とスナップショットのどちらかで立っていれば。"""
    out: dict[int, str] = {}
    for row in (cur, snap):
        for i, fx in enumerate((row or {}).get("fx") or []):
            if fx.get("state_volatile"):
                out.setdefault(i, fx.get("name") or f"#{i}")
    return out


def _unverified_out(rows: list[dict[str, Any]]) -> dict[str, Any]:
    if not rows:
        return {}
    return {
        "unverified_fx": rows,
        "unverified_note": "これらのプラグインは読むたびに中身が変わるので、中身（音色・プリセット）が"
        "スナップショットと同じかを比べられません。ほかが同じなので送り直していません。"
        "中身も戻すときは reload_plugins=true で呼び直してください（プラグインを読み直します）",
    }


def _final_order(
    cur_order: list[str],
    saved_order: list[str],
    create: list[str],
    remove: set[str],
    full: bool,
) -> list[str]:
    """戻した後の並び。全部戻すときはスナップショットの並び、そうでなければ今の並びを保つ。"""
    present = [g for g in cur_order if g not in remove]
    if full:
        in_snap = set(saved_order)
        out = [g for g in saved_order if g in present or g in create]
        # スナップショットに無い（後から足して残す）トラックは、今の並びで直前にある
        # スナップショットのトラックの後ろに置く
        for i, g in enumerate(present):
            if g in in_snap:
                continue
            prev = next((p for p in reversed(present[:i]) if p in in_snap or p in out), None)
            pos = out.index(prev) + 1 if prev in out else 0
            out.insert(pos, g)
        return out
    out = list(present)
    for g in sorted(create, key=saved_order.index):
        pos = min(saved_order.index(g), len(out))
        out.insert(pos, g)
    return out


def restore_snapshot(
    tr: Transport,
    id: str,  # noqa: A002 - LLM から見える名前
    *,
    tracks: Any = None,
    parts: Any = None,
    remove_extra: bool = False,
    dry_run: bool = False,
    reload_plugins: bool = False,
    timeout: float | None = 120.0,
) -> dict[str, Any]:
    if not all(isinstance(x, bool) for x in (remove_extra, dry_run, reload_plugins)):
        raise TypeError("remove_extra / dry_run / reload_plugins は true / false で指定してください")
    part_list = _parts(parts)
    current = _capture(tr)
    store, _ = _store_dir(current["project"])
    row = _find(_read_index(store), id, "id")
    doc = _read_doc(store, row["id"])
    snap = _doc_state(doc)
    label = row.get("name") or row["id"]

    only = _resolve_tracks(tracks, [snap, current]) if tracks is not None else None
    if dry_run:
        out = {"dry_run": True, "a": "current", "b": _meta_out(doc["meta"]),
               **_limit_to_parts(diff_states(current, snap, only), part_list)}
        if part_list is not None:
            out["parts"] = part_list
        return out
    if only is not None and remove_extra:
        raise ValueError("remove_extra は tracks を指定しないとき（全部戻すとき）だけ使えます")

    cur_t, snap_t = _by_guid(current), _by_guid(snap)
    cur_order, saved_order = _order(current), _order(snap)
    full = part_list is None
    track_parts = [p for p in (part_list or TRACK_PARTS) if p in TRACK_PARTS]
    # 離れた位置にある行は別の部分として一緒に差し替える
    if "sends" in track_parts:
        track_parts.append("mainsend")
    if "fx" in track_parts:
        track_parts.append("fx_enabled")

    targets = [g for g in [*saved_order, *(t["guid"] for t in snap["tracks"] if t.get("master"))]
               if only is None or g in only]
    if not full and not track_parts:
        targets = []  # テンポ・マーカーだけ戻す
    create = [g for g in targets if g not in cur_t and not snap_t[g].get("master")]
    extra = [g for g in cur_order if g not in snap_t]
    remove = set(extra) if (remove_extra and only is None) else set()
    order = _final_order(cur_order, saved_order, create, remove, full and only is None)
    final = set(order)

    # 戻さないトラックに残るアイテムの GUID（重なったら戻す側を振り直す）
    taken: set[str] = set()
    restoring = set(targets)
    for t in current["tracks"]:
        if t["guid"] in restoring or t["guid"] in remove:
            continue
        taken.update(i.get("guid") for i in t.get("items") or [] if i.get("guid"))

    plan_set: list[dict[str, Any]] = []
    restored: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []
    regenerated = 0
    skipped = 0
    for g in targets:
        s = snap_t[g]
        is_master = bool(s.get("master"))
        snap_chunk, _ = rpp.placeholder_auxrecv(
            rpp.parse(s["chunk"]), saved_order, lambda x: x in final
        )
        missing = [
            {"track": _label(s), "from_index": i}
            for i in rpp.aux_sources(rpp.parse(s["chunk"]))
            if not (0 <= i < len(saved_order) and saved_order[i] in final)
        ]
        cur_row = cur_t.get(g)
        cur_chunk = None
        if cur_row is None:
            merged = snap_chunk
            used_parts = ["all"]
        else:
            cur_chunk, _ = rpp.placeholder_auxrecv(
                rpp.parse(cur_row["chunk"]), cur_order, lambda x: x in final
            )
            if full:
                merged = snap_chunk
                used_parts = ["all"]
            else:
                merged = cur_chunk
                for p in track_parts:
                    merged = rpp.replace_part(merged, snap_chunk, p)
                used_parts = [p for p in track_parts if p in TRACK_PARTS]
        # アイテムの GUID の重なり
        kids = []
        for c in merged.root.children:
            if isinstance(c, rpp.Block) and c.tag == "ITEM":
                ig = rpp.item_guid(c)
                if ig in taken:
                    c = rpp.regenerate_item_guids(c)
                    regenerated += 1
                    ig = rpp.item_guid(c)
                if ig:
                    taken.add(ig)
            kids.append(c)
        merged = rpp.Chunk(rpp.Block(merged.root.head, kids, merged.root.tail),
                           merged.before, merged.after)
        text = rpp.serialize(merged)
        # 捨てたセンドは、戻した結果が今と同じ（送り元ごと消えていた）ときも返す。
        # 返さないと「サイドチェインが無くなった」ことが LLM に伝わらない
        if "sends" in used_parts or "all" in used_parts:
            dropped.extend(missing)
        if cur_chunk is not None:
            if rpp.comparable_text(merged) == rpp.comparable_text(cur_chunk):
                skipped += 1
                continue
            # 読むたびに中身が変わるプラグイン（Kontakt など）は中身を比べられない。
            # ほかが同じなら送り直さない（読み直しで止まり、undo も増えるので）。
            # 中身を変えていた場合に備えて unverified_fx で伝え、reload_plugins で送れるようにする
            vol = _volatile_fx(cur_row, s if ("fx" in used_parts or "all" in used_parts) else None)
            if vol and not reload_plugins and rpp.comparable_text(
                merged, vol
            ) == rpp.comparable_text(cur_chunk, vol):
                skipped += 1
                unverified.extend({"track": _label(s), "fx": n} for n in vol.values())
                continue
        plan_set.append({"guid": g, "master": is_master, "name": _label(s), "chunk": text})
        restored.append({"track": _label(s), "parts": used_parts})

    want_tempo = only is None and (part_list is None or "tempo" in part_list)
    want_markers = only is None and (part_list is None or "markers" in part_list)
    tempo_changed = want_tempo and _tempo_rows(current.get("tempo")) != _tempo_rows(snap.get("tempo"))
    markers_changed = want_markers and _diff_markers(
        current.get("markers") or [], snap.get("markers") or []
    ) is not None
    reorder = order != [g for g in cur_order if g not in remove] or bool(create)

    nothing = not plan_set and not remove and not tempo_changed and not markers_changed and not reorder
    undo = f"MCP: restore {label}"
    if nothing:
        return {"restored": [], "recreated": [], "kept": [_label(cur_t[g]) for g in extra],
                "skipped_unchanged": skipped, "dropped_sends": dropped,
                **_unverified_out(unverified), "auto_snapshot": None,
                "undo": None, "message": "スナップショットと今は同じです（何も変えていません）"}

    # 1. 今の状態を自動で残す（undo が重くて失敗したときや、REAPER を閉じた後でも戻れるように）
    auto = _store(store, current, name=None, note=f"before-restore {label}", auto=True)

    plan: dict[str, Any] = {
        "tempo": snap.get("tempo") if tempo_changed else None,
        "markers": snap.get("markers") if markers_changed else None,
        "remove": sorted(remove, key=cur_order.index),
        "create": create,
        "order": order if reorder else None,
        "set": plan_set,
    }
    if plan["markers"] is not None:
        plan["markers"] = list(plan["markers"])
    body = _RESTORE_LUA % {"plan": lua_literal(_lua_safe(plan))}
    result = tr.call(build_chunk(body), undo=undo, timeout=timeout)

    out = {
        "restored": restored,
        "recreated": [_label(snap_t[g]) for g in create],
        "kept": [_label(cur_t[g]) for g in extra if g not in remove],
        "removed": [_label(cur_t[g]) for g in extra if g in remove],
        "skipped_unchanged": skipped,
        "dropped_sends": dropped,
        **_unverified_out(unverified),
        "auto_snapshot": auto["meta"]["id"],
        "undo": undo,
    }
    if tempo_changed:
        out["tempo"] = True
    if markers_changed:
        out["markers"] = True
    if reorder:
        out["reordered"] = True
    if regenerated:
        out["item_guids_regenerated"] = regenerated
    if only is not None and set(part_list or PROJECT_PARTS) & set(PROJECT_PARTS):
        out["note"] = "tracks を指定したので tempo / markers は戻していません"
    if isinstance(result, dict) and "track_count" in result:
        out["track_count"] = result["track_count"]
    return out


def _lua_safe(value: Any) -> Any:
    """``lua_literal`` に渡せる形にする（None のキーを落とす）。"""
    if isinstance(value, dict):
        return {k: _lua_safe(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_lua_safe(v) for v in value]
    return copy.copy(value)
