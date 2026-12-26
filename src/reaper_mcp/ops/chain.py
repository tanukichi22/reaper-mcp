"""L1 ops: 保存した FX チェーンの保存と呼び出し。

**呼び出しは REAPER の API 1 回。** ``TrackFX_AddByName`` に ``FXChains/`` からの相対名を渡すと、
ファイル内の FX がバイパス状態ごと全部挿さる（実測）。ステートチャンクは書き換えない。

**保存はチャンクを読むだけ。** 切り出しとファイル書き込みは Python 側（``core/fxchain.py``）。
ファイルは REAPER の ``GetResourcePath()`` の下に書く。ポータブル版でもずれない。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core import fxchain
from ..core.luagen import build_chunk, lua_literal
from ..transport.base import Transport
from .fx import _at_index, check_fx_spec, check_fx_target, fx_targets
from .track import check_track_spec

__all__ = ["resource_dir", "chains", "add_chain", "save_chain"]

_RESOURCE = build_chunk("return { resource = _R.GetResourcePath() }")


def resource_dir(tr: Transport) -> Path:
    """REAPER が実際に使っているリソースフォルダ（1 往復）。"""
    raw = tr.call(_RESOURCE).get("resource")
    if not raw:
        raise ValueError("REAPER のリソースフォルダが分かりませんでした")
    return Path(raw)


def chains(resource: Path) -> list[fxchain.ChainInfo]:
    return fxchain.list_chains(resource)


# --------------------------------------------------------------------------
# 呼び出し: add_fx(chain=)
# --------------------------------------------------------------------------


def add_chain(
    tr: Transport, track: Any, chain: str, *, at: int | None = None, item: Any = None
) -> dict[str, Any]:
    """保存した FX チェーンを挿す。複数トラックでも 1 往復・1 undo（名前の解決に +1 往復）。

    **入っていないプラグインは、REAPER がエラーにせず空の代役を黙って挿す**。
    挿した後に ``fx_ident`` が空のものがあれば、挿したものを全部消してエラーにする。

    楽器を含むチェーンで ``at`` を省略したら、チェーンごとトラックの先頭に挿す
    （末尾だと前段の FX に信号が来ない。``add_fx`` の ``moved_to_top`` と同じ理由）。
    """
    check_fx_target(track, item)
    slot = _at_index(at, what="at")
    info = fxchain.resolve_chain(fxchain.list_chains(resource_dir(tr)), chain)

    body = "\n".join(
        [
            f"local rel = {lua_literal(info.relpath)}",
            f"local label = {lua_literal(info.name)}",
            f"local at = {lua_literal(slot)}",
            f"local instrument = {lua_literal(info.instrument)}",
            fx_targets(track, item),
            "local out = arr({})",
            "local refs = {}",
            "local missing, seen_missing = {}, {}",
            "",
            "local ok, err = pcall(function()",
            "for _, t in ipairs(targets) do",
            "  local tr = t.tr",
            "  local before = _R.TrackFX_GetCount(tr)",
            "  local pos, moved = at, false",
            "  if pos == nil then",
            "    if instrument and before > 0 then pos, moved = 0, true else pos = before end",
            "  end",
            "  if pos > before then pos = before end",
            # 末尾は -1。-1000-i は途中に挿すときだけ使う（実機で確かめた形）
            "  local inst = (pos == before) and -1 or (-1000 - pos)",
            "  local t0 = _R.time_precise()",
            "  local j = _R.TrackFX_AddByName(tr, rel, false, inst)",
            "  local ms = (_R.time_precise() - t0) * 1000.0",
            "  local added = _R.TrackFX_GetCount(tr) - before",
            "  if j == nil or j < 0 or added <= 0 then",
            "    error(string.format(\"チェーン '%s' を読み込めませんでした\""
            " .. \"（ファイルが壊れているか、中に FX がありません）\", label), 0)",
            "  end",
            "  for k = pos, pos + added - 1 do",
            "    refs[#refs + 1] = { tr = tr, guid = fx_guid(tr, k) }",
            "  end",
            "  for k = pos, pos + added - 1 do",
            "    local nm = fx_name(tr, k)",
            "    local _, ident = _R.TrackFX_GetNamedConfigParm(tr, k, \"fx_ident\")",
            # 入っていないプラグインは ident が空の代役になる。Container は元から空でありうる
            "    if (ident or \"\") == \"\" and not nm:find(\"^Container\") and not seen_missing[nm] then",
            "      seen_missing[nm] = true",
            "      missing[#missing + 1] = nm",
            "    end",
            "    local row = fx_summary(tr, k)",
            "    if k == pos then row.elapsed_ms = ms end",
            "    if moved then row.moved_to_top = true end",
            "    out[#out + 1] = row",
            "  end",
            "end",
            "if #missing > 0 then",
            "  error(string.format(\"チェーン '%s' に、この PC に入っていないプラグインがあります: %s。\""
            " .. \"挿したものは取り消しました\", label, table.concat(missing, \" / \")), 0)",
            "end",
            "end)",
            "if not ok then",
            "  remove_inserted(refs)",
            "  error(tostring(err), 0)",
            "end",
            "return { chain = label, fx = out, count = #out }",
        ]
    )
    return tr.call(build_chunk(body), undo=f"MCP: add chain ({info.name})")


# --------------------------------------------------------------------------
# 保存: save_chain
# --------------------------------------------------------------------------


def save_chain(
    tr: Transport,
    track: Any,
    name: str,
    *,
    fx: Any = None,
    note: str | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """トラックの FX を ``FXChains/<name>.RfxChain`` に保存する（undo で戻らない）。

    ``fx`` を省略するとトラックの FX 全部。指定したときもチェーン内の並び順で保存する。
    """
    if isinstance(track, (list, tuple)):
        raise ValueError("save_chain の track は 1 本だけ指定してください")
    check_track_spec(track)
    name = fxchain.normalize_chain_name(name)
    if fx is not None:
        check_fx_spec(fx)
    if note is not None and not isinstance(note, str):
        raise TypeError("note は文字列で指定してください")
    if not isinstance(overwrite, bool):
        raise TypeError("overwrite は true / false で指定してください")

    body = "\n".join(
        [
            f"local fx_spec = {lua_literal(fx)}",
            f"local tr = resolve_tracks({lua_literal(track)})[1].tr",
            "if _R.TrackFX_GetCount(tr) == 0 then",
            "  error(string.format(\"トラック '%s' に FX がありません\", track_name(tr)), 0)",
            "end",
            "local guids = nil",
            "if fx_spec ~= nil then",
            "  guids = arr({})",
            "  for _, hit in ipairs(resolve_fxs(tr, fx_spec)) do guids[#guids + 1] = hit.guid end",
            "end",
            "local _, chunk = _R.GetTrackStateChunk(tr, \"\", false)",
            "return { track = track_name(tr), resource = _R.GetResourcePath(),",
            "         chunk = chunk, guids = guids }",
        ]
    )
    got = tr.call(build_chunk(body))
    resource = Path(got["resource"])

    blocks = fxchain.extract_fx_blocks(got.get("chunk") or "")
    wanted = got.get("guids")
    if wanted is not None:
        keys = {g.upper() for g in wanted}
        blocks = [b for b in blocks if b.guid is not None and b.guid.upper() in keys]
    if not blocks:
        raise ValueError(
            f"トラック '{got.get('track')}' の FX をチャンクから取り出せませんでした"
        )

    text = fxchain.chain_text(blocks)
    try:
        path, overwritten = fxchain.write_chain(resource, name, text, overwrite=overwrite)
        if note is not None:
            fxchain.save_note(resource, name, note)
    except OSError as exc:
        raise ValueError(f"チェーンを書き込めませんでした: {exc}") from None

    result: dict[str, Any] = {
        "name": name,
        "track": got.get("track"),
        "file": str(path),
        "fx": [one.name for one in fxchain.read_chain_fx(text)],
        "bytes": len(text.encode("utf-8")),
        "overwritten": overwritten,
    }
    notes = fxchain.load_notes(resource).get(name)
    if isinstance(notes, dict) and notes.get("note"):
        result["note"] = notes["note"]
    return result
