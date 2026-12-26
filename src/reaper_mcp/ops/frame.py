"""L1 ops: 映像を 1 コマずつ画像にする。

ReaScript に「今の映像を画像で返す」API は無い。1 コマぶんだけ GIF に書き出して代わりにする。
REAPER 7.80 で確かめた前提:

* GIF は REAPER 自身が書ける（FFmpeg も追加のパッケージも要らない）。1 コマ 0.6 秒ほど
* ``RENDER_FORMAT`` の中身は ``" FIG"`` + 幅・高さ（int32）+ fps（float32）+ フラグ（int32）。
  フラグ 1 = 縦横比を保つ（余白は黒）。0 だと引き伸ばされる
* コマの境目ちょうどの時刻から書くと **1 コマ前**が出る。半コマ後ろへずらす
* レンダ設定は undo で戻らない。形式や末尾の余白も含めて、借りたら返す
"""

from __future__ import annotations

import base64
import struct
import tempfile
import uuid
from pathlib import Path
from typing import Any

from ..core.luagen import build_chunk, lua_literal
from ..core.units import parse_position
from ..transport.base import Transport
from .render import RENDER_ACTION, add_offline_warning

__all__ = ["video_frame", "MAX_FRAMES"]

#: 1 回に書くコマ数の上限。1 コマごとに REAPER の画面が止まる
MAX_FRAMES = 8
#: 大きさを決めないときの長辺（px）
DEFAULT_EDGE = 960
SIZE_RANGE = (16, 1920)

_PROBE = """
local ats = %s
if _R.GetPlayState() & 4 ~= 0 then error("録音中は映像を書き出せません", 0) end
local times = arr({})
if ats == nil then times[1] = _R.GetCursorPosition()
else for _, at in ipairs(ats) do times[#times + 1] = to_time(at) end end
local labels = arr({})
for _, t in ipairs(times) do labels[#labels + 1] = time_to_mbt(t) end
local function config(name)
  local ok, v = _R.get_config_var_string(name)
  return ok and tonumber(v) or 0
end
return { times = times, labels = labels, fps = _R.TimeMap_curFrameRate(0),
         width = config("projvidw"), height = config("projvidh") }
"""

_RENDER = """
local job = %s
local STR = { "RENDER_FORMAT", "RENDER_FORMAT2" }
local NUM = { "RENDER_TAILFLAG", "RENDER_NORMALIZE" }
local offline = media_online()
local snap, more = render_snapshot(), {}
for _, k in ipairs(STR) do more[k] = select(2, _R.GetSetProjectInfo_String(0, k, "", false)) or "" end
for _, k in ipairs(NUM) do more[k] = _R.GetSetProjectInfo(0, k, 0, false) end
local ok, err = pcall(function()
  _R.GetSetProjectInfo_String(0, "RENDER_FORMAT", job.format, true)
  _R.GetSetProjectInfo_String(0, "RENDER_FORMAT2", "", true)
  for _, k in ipairs(NUM) do _R.GetSetProjectInfo(0, k, 0, true) end
  _R.GetSetProjectInfo(0, "RENDER_SETTINGS", render_settings_with(0), true)
  for _, shot in ipairs(job.shots) do
    render_apply(job.dir, shot.name, { flag = 0, start = shot.start, stop = shot.stop })
    local targets = render_targets()
    if #targets ~= 1 or path_name(targets[1]) ~= shot.name then
      error("映像の書き出し先を決められませんでした: " .. table.concat(targets, " / "), 0)
    end
    _R.Main_OnCommand(ACTION, 0)
  end
end)
for _, k in ipairs(STR) do _R.GetSetProjectInfo_String(0, k, more[k], true) end
for _, k in ipairs(NUM) do _R.GetSetProjectInfo(0, k, more[k], true) end
render_restore(snap)
if not ok then error(err, 0) end
return { offline = offline }
""".replace("ACTION", str(RENDER_ACTION))


def _check_size(size: Any) -> tuple[int, int] | None:
    if size is None:
        return None
    lo, hi = SIZE_RANGE
    if (
        not isinstance(size, (list, tuple))
        or len(size) != 2
        or any(isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi for v in size)
    ):
        raise ValueError(f"size は [幅, 高さ]（{lo}〜{hi} の整数）で指定してください: {size!r}")
    return size[0], size[1]


def _default_size(width: float, height: float) -> tuple[int, int]:
    """プロジェクトの映像サイズの縦横比で、長辺を ``DEFAULT_EDGE`` 以内にする。未設定なら 16:9。"""
    if width <= 0 or height <= 0:
        return DEFAULT_EDGE, DEFAULT_EDGE * 9 // 16
    scale = min(1.0, DEFAULT_EDGE / max(width, height))
    return max(16, round(width * scale / 2) * 2), max(16, round(height * scale / 2) * 2)


def video_frame(
    tr: Transport, at: Any = None, *, size: Any = None, timeout: float = 600.0
) -> tuple[dict[str, Any], list[bytes]]:
    """``at`` の位置の映像を書き出し、（情報, GIF の中身の並び）を返す。プロジェクトは変えない。"""
    wanted = _check_size(size)
    ats = None
    if at is not None:
        many = list(at) if isinstance(at, (list, tuple)) else [at]
        if not 1 <= len(many) <= MAX_FRAMES:
            raise ValueError(f"at は 1〜{MAX_FRAMES} 個で指定してください（{len(many)} 個）")
        ats = [parse_position(one) for one in many]

    got = tr.call(build_chunk(_PROBE % lua_literal(ats)), undo=None)
    fps = float(got.get("fps") or 0) or 30.0
    width, height = wanted or _default_size(got.get("width") or 0, got.get("height") or 0)
    config = b" FIG" + struct.pack("<iifi", width, height, fps, 1)

    folder = Path(tempfile.gettempdir()) / "reaper_mcp_frames"
    folder.mkdir(parents=True, exist_ok=True)
    stem = uuid.uuid4().hex
    shots, files = [], []
    for i, t in enumerate(got["times"]):
        start = float(t) + 0.5 / fps
        files.append(folder / f"{stem}-{i}.gif")
        shots.append({"name": files[-1].name, "start": start, "stop": start + 0.5 / fps})
    job = {"dir": str(folder), "format": base64.b64encode(config).decode(), "shots": shots}
    try:
        done = tr.call(build_chunk(_RENDER % lua_literal(job)), undo=None, timeout=timeout)
        images = []
        for path in files:
            if not path.is_file() or path.stat().st_size == 0:
                raise ValueError("REAPER が映像を書き出しませんでした（書き出しを中止した可能性があります）")
            images.append(path.read_bytes())
    finally:
        for path in files:
            path.unlink(missing_ok=True)

    info: dict[str, Any] = {
        "frames": [
            {"at": label, "time": t} for label, t in zip(got["labels"], got["times"], strict=True)
        ],
        "size": [width, height],
    }
    add_offline_warning(info, done.get("offline"))
    return info, images
