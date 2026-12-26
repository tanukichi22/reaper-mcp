"""L1 ops: レンダリング（undo で戻らない）。

実機で測った 3 つが、そのままこのファイルの形を決めている。

1. ``RENDER_FILE`` は**ディレクトリ**。フルパスを入れると ``song.wav`` という名前の
   フォルダが作られ、中にプロジェクト名のファイルが書かれる。**エラーは出ない**
2. ``RENDER_TARGETS`` が展開後の絶対パスをレンダせずに返す。**照合はこれでやる**
3. 既存ファイルがあると REAPER は**モーダルダイアログを出してブリッジごと止まる**
   （実測で 130 秒止めた）。``overwrite=True`` は「REAPER に上書きさせる」ではなく
   「**Python が先に消す**」

したがって往復は 3 回になる —— 解決 / 照合 / 実行。
レンダ本体が秒単位なので、16ms の往復を惜しんで 1 回に畳む理由がない。
"""

from __future__ import annotations

import math
import os
import re
from pathlib import Path, PurePath
from typing import Any

from ..core.luagen import build_chunk, lua_literal
from ..core.units import parse_position
from ..transport.base import Transport
from .track import check_track_spec

__all__ = ["render", "BOUNDS", "RENDER_ACTION", "DEFAULT_TIMEOUT", "MAX_FILES", "RENDER_MEASURES"]

#: ``File: Render project, using the most recent render settings, auto-close render window``
#: 41824（自動で閉じない版）はレンダウィンドウを画面に残す。**LLM からは閉じられない**。
RENDER_ACTION = 42230

BOUNDS = ("project", "time_selection")

DEFAULT_TIMEOUT = 600.0

#: ファイル名に入っていたら止める文字。
#: ``$`` は REAPER のワイルドカード（``$project`` がプロジェクト名に展開される）、
#: ``;`` は RENDER_TARGETS の区切り（複数ターゲットと区別がつかなくなる）。
FORBIDDEN_IN_NAME = ("$", ";")


def _split_output(output: Any) -> tuple[str, str]:
    """``output`` を（ディレクトリ, ファイル名）に割る。相対のままでも構わない。"""
    if not isinstance(output, str) or not output.strip():
        raise ValueError(
            "output に書き出し先を指定してください"
            '（絶対パス、またはプロジェクトからの相対パス。例 "mix/song.wav"）'
        )
    text = output.strip()
    pure = PurePath(text)
    name = pure.name
    if not name or name.startswith("."):
        raise ValueError(
            f"output のファイル名が読み取れません: {output!r}"
            '（例 "D:/mix/song.wav" / "song.wav"）'
        )
    for ch in FORBIDDEN_IN_NAME:
        if ch in name:
            reason = (
                "REAPER のワイルドカードとして別の名前に展開されます"
                if ch == "$"
                else "書き出し先の区切り文字なので、複数ファイルと区別できません"
            )
            raise ValueError(
                f"ファイル名に '{ch}' は使えません: {name!r}（{reason}）"
            )
    return str(pure.parent) if str(pure.parent) != "." else "", name


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def _matches_expected(target: str, directory: str, name: str) -> bool:
    """REAPER が言うパスが、こちらの意図と同じか。

    拡張子は**プロジェクトのフォーマット次第**で Python からは分からない
    （wav なら ``song.wav``）。ディレクトリと、拡張子を落とした名前で照合する。
    """
    got = PurePath(target)
    if not _same_path(str(got.parent), directory):
        return False
    return got.stem == PurePath(name).stem or got.name == name


def _assert_writable(directory: Path) -> None:
    """書けることを**先に**確かめる。REAPER に書けないパスを渡さない。

    書けないときに REAPER が何を出すかは測っていない。モーダルなら上書き確認と同じ
    事故（ブリッジごと停止）になるので、そもそも渡さない。
    """
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ValueError(f"書き出し先のフォルダを作れません: {directory}（{exc.strerror or exc}）")

    probe = directory / ".reaper-mcp-write-test"
    try:
        probe.write_bytes(b"")
        probe.unlink()
    except OSError as exc:
        raise ValueError(
            f"書き出し先のフォルダに書き込めません: {directory}（{exc.strerror or exc}）"
        )


def _hook_lua(hook: str | None) -> str:
    """書き出しの直前・直後に挟む Lua。``hook.before`` / ``hook.after`` を定義し、
    ``hook.result`` に返したい値を入れる。"""
    return "local hook = {}\n" + (hook or "")


def _run_lines(restore: str) -> list[str]:
    """書き出しの本体。**途中でエラーになっても、借りた設定と hook の後始末は必ず通す。**"""
    return [
        "local t0 = _R.time_precise()",
        "local ok, err = pcall(function()",
        "  if hook.before then hook.before() end",
        f"  _R.Main_OnCommand({RENDER_ACTION}, 0)  -- ここで REAPER の UI が止まる",
        "end)",
        "local ms = (_R.time_precise() - t0) * 1000.0",
        "if hook.after then hook.after() end",
        restore,
        "if not ok then error(err, 0) end",
    ]


def _bounds_spec(bounds: Any) -> dict[str, Any]:
    if isinstance(bounds, str):
        if bounds not in BOUNDS:
            raise ValueError(
                f'bounds は {" / ".join(BOUNDS)} か [開始, 終了] で指定してください: {bounds!r}'
            )
        return {"kind": bounds}
    if isinstance(bounds, (list, tuple)):
        if len(bounds) != 2:
            raise ValueError(
                'bounds を範囲で指定するときは [開始, 終了] の 2 つです（例 ["bar 1", "bar 9"]）'
            )
        return {"kind": "span", "at": parse_position(bounds[0]), "to": parse_position(bounds[1])}
    raise TypeError(
        f'bounds は {" / ".join(BOUNDS)} か [開始, 終了] で指定してください: {bounds!r}'
    )


def render(
    tr: Transport,
    output: str,
    *,
    bounds: Any = "project",
    overwrite: bool = False,
    stems: Any = None,
    through_master: bool = False,
    regions: Any = None,
    measure: Any = False,
    name: Any = None,
    limits: Any = None,
    timeout: float = DEFAULT_TIMEOUT,
    hook: str | None = None,
) -> dict[str, Any]:
    """プロジェクトを書き出す。**undo では戻らない唯一のツール。**

    `output` は絶対パスか、プロジェクトフォルダからの相対パス。
    拡張子はプロジェクトのレンダ設定に従うので、指定しても無視されうる。

    ``stems`` / ``regions`` があるときは ``output`` を**フォルダ**として扱い、
    ファイル名はこちらで決める。``measure`` で書いたファイルを測る。
    ``name`` でその付け方（``"SE_$region"``）を変えられる。``limits`` は測った値との照合。
    ``hook`` は ``tune`` 用（ツールの引数ではない。``_run_lines``）。
    """
    if not isinstance(through_master, bool):
        raise TypeError("through_master は true / false で指定してください")
    wanted = _render_measures(measure)
    checks = _parse_limits(limits)
    if any(key in LOUDNESS_KEYS for key in checks) and "loudness" not in wanted:
        wanted = ["loudness", *wanted]
    if stems is not None or regions is not None:
        return _render_multi(
            tr, output, bounds=bounds, overwrite=overwrite, stems=stems,
            through_master=through_master, regions=regions, wanted=wanted, checks=checks, name=name,
            timeout=timeout, hook=hook,
        )
    if name is not None:
        raise ValueError("name は stems / regions と一緒に指定してください（1 ファイルなら output が名前です）")
    if through_master:
        raise ValueError("through_master は stems と一緒に指定してください")
    directory, filename = _split_output(output)
    bounds_spec = _bounds_spec(bounds)

    # ---- 1 往復目: 相対パスを解決する（設定は触らない） -----------------------
    resolved = tr.call(
        build_chunk(
            "\n".join(
                [
                    f"local dir = render_dir({lua_literal(directory)})",
                    f"local bounds = render_bounds({lua_literal(bounds_spec)})",
                    "return { dir = dir, bounds = bounds }",
                ]
            )
        ),
        undo=None,
    )
    directory = str(resolved["dir"])

    # ---- Python: フォルダを作り、書けることを確かめる -------------------------
    out_dir = Path(directory)
    _assert_writable(out_dir)

    # ---- 2 往復目: REAPER に「何を書くつもりか」を言わせる（設定は借りて返す） --
    probe = tr.call(
        build_chunk(
            "\n".join(
                [
                    f"local dir, name = {lua_literal(directory)}, {lua_literal(filename)}",
                    f"local bounds = render_bounds({lua_literal(bounds_spec)})",
                    "local snap = render_snapshot()",
                    "render_apply(dir, name, bounds)",
                    "local targets = render_targets()",
                    "render_restore(snap)  -- 設定は借りて返す（undo では戻らないので）",
                    "return { targets = targets, bounds = bounds }",
                ]
            )
        ),
        undo=None,
    )
    targets = [str(t) for t in (probe.get("targets") or [])]

    if not targets:
        raise ValueError(
            f"REAPER が書き出すファイルがありません（出力先: {directory} / {filename}）。"
            "レンダ設定かファイル名を見直してください"
        )
    if len(targets) > 1:
        raise ValueError(
            "REAPER は複数のファイルを書こうとしています:\n  "
            + "\n  ".join(targets)
            + "\nファイル名を 1 つ指定したときは 1 ファイルだけを書きます"
            "（ステムやリージョンごとに書くなら stems / regions を使うか、"
            "プロジェクトのレンダ設定を戻してください）"
        )

    target = targets[0]
    if not _matches_expected(target, directory, filename):
        raise ValueError(
            f"REAPER が書こうとしているのは指定した場所ではありません。\n"
            f"  指定: {os.path.join(directory, filename)}\n"
            f"  REAPER: {target}\n"
            "名前にワイルドカード（$）が入っていないか、"
            "プロジェクトのレンダ設定の出力フォーマットが拡張子と食い違っていないか"
            "確認してください"
        )

    # ---- Python: 上書きの判断。**REAPER に上書きさせない** -------------
    existing = Path(target)
    overwritten = False
    if existing.exists():
        if not overwrite:
            raise ValueError(
                f"書き出し先が既にあります: {target}\n"
                "上書きするなら overwrite=true を付けてください"
            )
        try:
            existing.unlink()
        except OSError as exc:
            raise ValueError(
                f"既存のファイルを消せませんでした: {target}（{exc.strerror or exc}）。"
                "REAPER や他のアプリで開かれていないか確認してください"
            )
        overwritten = True

    # ---- 3 往復目: 実行。UI はこの間止まる ------------------------------------
    result = tr.call(
        build_chunk(
            "\n".join(
                [
                    f"local dir, name = {lua_literal(directory)}, {lua_literal(filename)}",
                    f"local expected = {lua_literal(target)}",
                    "local offline = media_online()  -- 背面の REAPER は無音を書く",
                    f"local bounds = render_bounds({lua_literal(bounds_spec)})",
                    _hook_lua(hook),
                    "local snap = render_snapshot()",
                    "render_apply(dir, name, bounds)",
                    "",
                    "-- 実行の直前にもう一度照合する（この間に設定が変わっていたら止める）",
                    "local targets = render_targets()",
                    "if #targets ~= 1 or targets[1] ~= expected then",
                    "  render_restore(snap)",
                    "  error(string.format(",
                    '    "書き出し先が直前に変わりました（%s → %s）。もう一度呼んでください",',
                    "    expected, targets[1] or '(なし)'), 0)",
                    "end",
                    "",
                    *_run_lines("render_restore(snap)"),
                    "",
                    "return { render_ms = ms, file = expected, info = rendered_info(expected),",
                    "  bounds = bounds, offline = offline, hook = hook.result }",
                ]
            )
        ),
        # レンダはプロジェクトを変えない（設定も戻す）ので undo ブロックを作らない。
        # transport の再生と同じ理由。
        undo=None,
        timeout=timeout,
    )

    # ---- Python: 書けたことを実在で確かめる（返ってきた = 成功ではない） -------
    written = Path(target)
    if not written.exists():
        raise ValueError(
            f"レンダは実行されましたが {target} がありません。\n"
            "REAPER のレンダ設定（出力フォーマット・ステム）を確認してください"
        )
    size = written.stat().st_size
    if size == 0:
        raise ValueError(
            f"レンダは実行されましたが {target} が空です（0 バイト）。\n"
            "書き出す範囲に音が無いか、レンダ設定が壊れている可能性があります"
        )

    info = result.get("info") or {}
    bounds_out = result.get("bounds") or {}
    out: dict[str, Any] = {
        "file": target,
        "bytes": size,
        "seconds": info.get("seconds"),
        "channels": info.get("channels"),
        "samplerate": info.get("samplerate"),
        "bounds": bounds_spec["kind"],
        "overwritten": overwritten,
        "render_ms": round(float(result.get("render_ms") or 0.0), 1),
    }
    if bounds_out.get("start") is not None:
        out["range"] = [bounds_out.get("start"), bounds_out.get("stop")]
    if wanted:
        out["analysis"] = _measure_file(tr, target, wanted)
    _judge(out, [out], wanted, checks)
    add_offline_warning(out, result.get("offline"))
    if hook:
        out["hook"] = result.get("hook")
    return out


# ---------------------------------------------------------------- 計測

#: measure に書ける項目。テンポとキーはミックスの確認には要らないので受けない
RENDER_MEASURES = ("loudness", "spectrum")


def _render_measures(measure: Any) -> list[str]:
    if measure is False or measure is None:
        return []
    if measure is True:
        return ["loudness"]
    values = [measure] if isinstance(measure, str) else measure
    if not isinstance(values, (list, tuple)) or not values:
        raise ValueError('measure は true か ["loudness", "spectrum"] の配列で指定してください')
    unknown = [v for v in values if v not in RENDER_MEASURES]
    if unknown:
        raise ValueError(
            f"measure に知らない項目があります: {', '.join(map(str, unknown))}"
            f"（使えるのは {' / '.join(RENDER_MEASURES)}）"
        )
    return [m for m in RENDER_MEASURES if m in values]


def _measure_file(tr: Transport, path: str, wanted: list[str]) -> dict[str, Any]:
    """書いたファイルを ``analyze_audio`` と同じ中身で測る。"""
    from . import analyze as analyze_ops

    try:
        got = analyze_ops.analyze_audio(tr, path, measure=wanted)
    except ValueError as exc:
        # 無音のステム（ミュートしたトラックなど）は測れない。失敗にはしない
        return {"skipped": str(exc)}
    out: dict[str, Any] = dict(got.get("loudness") or {})
    if got.get("spectrum") is not None:
        out["spectrum"] = got["spectrum"]
    if got.get("skipped"):
        out["skipped"] = got["skipped"]
    return out


#: ``limits`` に書ける項目。長さ以外は ``measure`` の結果
LOUDNESS_KEYS = ("lufs_i", "lufs_s_max", "lufs_m_max", "true_peak_dbtp")
LIMIT_KEYS = (*LOUDNESS_KEYS, "seconds")


def _parse_limits(limits: Any) -> dict[str, tuple[float | None, float | None]]:
    """``{"true_peak_dbtp": -1, "lufs_i": [-18, -14]}`` を (下限, 上限) にする。数値だけなら上限。"""
    if limits is None:
        return {}
    example = '{"true_peak_dbtp": -1, "lufs_i": [-18, -14]}'
    if not isinstance(limits, dict) or not limits:
        raise ValueError(f"limits は {example} の形で指定してください: {limits!r}")

    def number(v: Any) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)

    out: dict[str, tuple[float | None, float | None]] = {}
    for key, value in limits.items():
        if key not in LIMIT_KEYS:
            raise ValueError(f"limits に知らない項目があります: {key}（使えるのは {' / '.join(LIMIT_KEYS)}）")
        if number(value):
            out[key] = (None, float(value))
            continue
        if (
            not isinstance(value, (list, tuple))
            or len(value) != 2
            or not all(v is None or number(v) for v in value)
            or value[0] is value[1] is None
        ):
            raise ValueError(f"limits の {key} は上限の数値か [下限, 上限] で指定してください: {value!r}")
        low, high = value
        if low is not None and high is not None and low > high:
            raise ValueError(f"limits の {key} の下限と上限が逆です: {value!r}")
        out[key] = (low, high)
    return out


def _judge(
    out: dict[str, Any],
    files: list[dict[str, Any]],
    wanted: list[str],
    checks: dict[str, tuple[float | None, float | None]],
) -> None:
    """測った値を ``limits`` と照らし合わせ、外れたものを ``warnings`` に入れる。

    測れなかった（無音など）ものは合格にしない。``within_limits`` を null にして知らせる。
    """
    warnings: list[str] = []
    tally = {"ok": 0, "out_of_range": 0, "not_measured": 0}
    for f in files if checks else []:
        analysis = f.get("analysis") or {}
        bad, unknown = [], []
        for key, (low, high) in checks.items():
            value = f.get("seconds") if key == "seconds" else analysis.get(key)
            if not isinstance(value, (int, float)):
                unknown.append(key)
            elif low is not None and value < low:
                bad.append(f"{key} が {value:g}（下限 {low:g}）")
            elif high is not None and value > high:
                bad.append(f"{key} が {value:g}（上限 {high:g}）")
        label = PurePath(f["file"]).name
        if bad:
            warnings.append(f"{label}: " + "、".join(bad))
        if unknown:
            warnings.append(f"{label}: {', '.join(unknown)} を測れませんでした（無音か短すぎる可能性があります）")
        f["within_limits"] = False if bad else (None if unknown else True)
        tally["out_of_range" if bad else "not_measured" if unknown else "ok"] += 1
    if checks:
        out["limits"] = tally
    if wanted and "true_peak_dbtp" not in checks:
        warnings.extend(_peak_warnings(files))
    if warnings:
        out["warnings"] = warnings


def add_offline_warning(out: dict[str, Any], names: Any) -> None:
    """オンラインに戻せなかった素材を ``warnings`` に足す（``media_online`` の返り値）。"""
    names = list(names or [])
    if not names:
        return
    shown = ", ".join(names[:5]) + (f" ほか {len(names) - 5} 個" if len(names) > 5 else "")
    out.setdefault("warnings", []).append(
        f"オフラインか、読めない素材があります（書き出した範囲にあれば無音です）: {shown}"
    )


def _peak_warnings(files: list[dict[str, Any]]) -> list[str]:
    """0 dBTP を超えたときだけ警告する。目標値は配信先で違うのでサーバは決めない。"""
    out = []
    for f in files:
        tp = (f.get("analysis") or {}).get("true_peak_dbtp")
        if isinstance(tp, (int, float)) and tp > 0.0:
            out.append(f"{PurePath(f['file']).name} のトゥルーピークが {tp:+.1f} dBTP です（0 を超えています）")
    return out


# ------------------------------------------------- ステム・リージョン

#: 1 回で書くファイルの上限
MAX_FILES = 64

#: ファイル名にすると REAPER が別の名前にしかねない文字。照合が合わなくなるので先に止める
_BAD_NAME_CHARS = set('\\/:*?"<>|$;')

#: RENDER_SETTINGS の「書き出す元」
SOURCE_MASTER = 0
SOURCE_STEMS = 3
SOURCE_STEMS_VIA_MASTER = 128
SOURCE_MATRIX = 8


def _output_dir(output: Any) -> str:
    if not isinstance(output, str) or not output.strip():
        raise ValueError(
            "output に書き出し先のフォルダを指定してください"
            '（絶対パス、またはプロジェクトからの相対パス。例 "stems/"）'
        )
    text = output.strip()
    for ch in FORBIDDEN_IN_NAME:
        if ch in text:
            raise ValueError(f"output に '{ch}' は使えません: {text!r}")
    text = text.rstrip("/\\")
    return text


def _regions_spec(regions: Any) -> str | list[str]:
    if regions == "all":
        return "all"
    if isinstance(regions, str):
        return [regions]
    if (
        isinstance(regions, (list, tuple))
        and regions
        and all(isinstance(r, str) and r.strip() for r in regions)
    ):
        return [r.strip() for r in regions]
    raise ValueError('regions は "all" か、リージョン名の配列で指定してください（例 ["Verse 1", "Chorus"]）')


def _check_name(name: str, what: str, guid: str | None = None) -> None:
    if not name.strip():
        where = f"（guid {guid}）" if guid else ""
        raise ValueError(f"名前の無い{what}があります{where}。ファイル名にできないので、名前を付けてください")
    bad = sorted({c for c in name if c in _BAD_NAME_CHARS})
    if bad:
        raise ValueError(
            f"{what}の名前 {name!r} にファイル名に使えない文字があります（{' '.join(bad)}）。"
            "名前を変えてから書き出してください"
        )


def _render_multi(
    tr: Transport,
    output: Any,
    *,
    bounds: Any,
    overwrite: bool,
    stems: Any,
    through_master: bool,
    regions: Any,
    wanted: list[str],
    checks: dict[str, tuple[float | None, float | None]],
    name: Any,
    timeout: float,
    hook: str | None = None,
) -> dict[str, Any]:
    directory = _output_dir(output)
    pattern = _name_pattern(name, regions=regions is not None, stems=stems is not None)
    region_spec = _regions_spec(regions) if regions is not None else None
    if stems is not None:
        check_track_spec(stems)
    if region_spec is not None and bounds != "project":
        raise ValueError("regions と bounds は同時に指定できません（リージョンが書き出す範囲です）")
    use_matrix = isinstance(region_spec, list)
    if use_matrix and through_master:
        raise ValueError(
            "一部のリージョンだけを書くとき（レンダマトリクス）は through_master を使えません。"
            'regions="all" にするか、through_master を外してください'
        )
    bounds_spec = _bounds_spec(bounds) if region_spec is None else {"kind": "regions"}

    # ---- 1 往復目: フォルダ・トラック・リージョンを引き当てる（何も変えない） ----
    resolved = tr.call(
        build_chunk(
            "\n".join(
                [
                    f"local dir = render_dir({lua_literal(directory)})",
                    f"local spec = {lua_literal(stems)}",
                    "local tracks = arr({})",
                    "if spec ~= nil then",
                    "  for _, t in ipairs(resolve_tracks(spec)) do",
                    "    tracks[#tracks + 1] = { guid = track_guid(t.tr),",
                    "      name = track_name(t.tr), index = t.idx }",
                    "  end",
                    "end",
                    "return { dir = dir, tracks = tracks, regions = project_regions(),",
                    "  project = _R.GetProjectName(0, \"\") }",
                ]
            )
        ),
        undo=None,
    )
    directory = str(resolved["dir"])
    tracks: list[dict[str, Any]] = list(resolved.get("tracks") or [])
    all_regions: list[dict[str, Any]] = list(resolved.get("regions") or [])

    # 同じトラックを 2 回指したら 1 本にまとめる
    seen: set[str] = set()
    tracks = [t for t in tracks if not (t["guid"] in seen or seen.add(t["guid"]))]
    for t in tracks if "$track" in pattern else []:
        _check_name(str(t["name"]), "トラック", t["guid"])

    chosen: list[dict[str, Any]] = []
    if region_spec is not None:
        if not all_regions:
            raise ValueError("プロジェクトにリージョンがありません。markers で作ってから書き出してください")
        if region_spec == "all":
            chosen = all_regions
        else:
            for want in region_spec:
                hits = [r for r in all_regions if str(r["name"]).lower() == want.lower()]
                if not hits:
                    names = ", ".join(repr(r["name"]) for r in all_regions)
                    raise ValueError(f"リージョン {want!r} がありません（あるのは {names}）")
                if len(hits) > 1:
                    raise ValueError(
                        f"リージョン名 {want!r} が {len(hits)} 個あります（番号 "
                        + ", ".join(str(r["number"]) for r in hits)
                        + "）。ファイル名が重なるので、名前を変えてから書き出してください"
                    )
                if hits[0] not in chosen:
                    chosen.append(hits[0])
        for r in chosen:
            _check_name(str(r["name"]), "リージョン")

    # ---- Python: どのファイルができるはずか ----------------------------------
    expected: list[dict[str, Any]] = []
    if chosen and tracks:
        for r in chosen:
            for t in tracks:
                expected.append({"region": r["name"], "track": t["name"], "guid": t["guid"]})
    elif chosen:
        expected = [{"region": r["name"]} for r in chosen]
    else:
        expected = [{"track": t["name"], "guid": t["guid"]} for t in tracks]
    project = re.sub(r"\.rpp$", "", str(resolved.get("project") or ""), flags=re.IGNORECASE)
    if "$project" in pattern and not project:
        raise ValueError("プロジェクトがまだ保存されていないので、name に $project は使えません")
    for e in expected:
        values = {"$region": e.get("region"), "$track": e.get("track"), "$project": project}
        e["stem"] = _WILDCARD_RE.sub(lambda m, v=values: str(v[m.group(0)]), pattern)

    by_stem: dict[str, list[dict[str, Any]]] = {}
    for e in expected:
        by_stem.setdefault(e["stem"].lower(), []).append(e)
    dup = {k: v for k, v in by_stem.items() if len(v) > 1}
    if dup:
        lines = []
        for rows in dup.values():
            lines.append(
                f"{rows[0]['stem']}: "
                + ", ".join(str(r.get("guid") or r.get("region")) for r in rows)
            )
        raise ValueError(
            "同じ名前のファイルが複数できます（REAPER は -001 / -002 と番号を付けます）。"
            "トラックかリージョンの名前を変えてください:\n  " + "\n  ".join(lines)
        )
    if len(expected) > MAX_FILES:
        raise ValueError(
            f"{len(expected)} 個のファイルを書くことになります（1 回 {MAX_FILES} 個まで）。"
            "stems か regions を分けて呼んでください"
        )

    if use_matrix:
        source = SOURCE_MATRIX
    elif tracks:
        source = SOURCE_STEMS_VIA_MASTER if through_master else SOURCE_STEMS
    else:
        source = SOURCE_MASTER

    out_dir = Path(directory)
    _assert_writable(out_dir)

    plan = {
        "dir": directory,
        "pattern": pattern,
        "source": source,
        "guids": [t["guid"] for t in tracks],
        "regions": [r["number"] for r in chosen] if use_matrix else [],
        "matrix": use_matrix,
    }
    bounds_lua = (
        "{ flag = 3 }" if region_spec is not None else f"render_bounds({lua_literal(bounds_spec)})"
    )

    # ---- 2 往復目: 照合（選択・マトリクス・設定は借りて返す） -----------------
    probe = tr.call(
        build_chunk(
            "\n".join(
                [
                    f"local plan = {lua_literal(plan)}",
                    f"plan.bounds = {bounds_lua}",
                    "local snap = render_multi_apply(plan)",
                    "local ok, targets = pcall(render_targets)",
                    "render_multi_restore(snap)",
                    "if not ok then error(targets, 0) end",
                    "return { targets = targets, bounds = plan.bounds }",
                ]
            )
        ),
        undo=None,
    )
    targets = [str(t) for t in (probe.get("targets") or [])]
    matched = _match_targets(targets, expected, directory)

    # ---- Python: 上書きの判断は**全部について先に** -------------------
    existing = [m["file"] for m in matched if Path(m["file"]).exists()]
    if existing and not overwrite:
        raise ValueError(
            "書き出し先に既にファイルがあります:\n  "
            + "\n  ".join(existing)
            + "\n上書きするなら overwrite=true を付けてください"
        )
    for path in existing:
        try:
            Path(path).unlink()
        except OSError as exc:
            raise ValueError(
                f"既存のファイルを消せませんでした: {path}（{exc.strerror or exc}）。"
                "REAPER や他のアプリで開かれていないか確認してください"
            )

    # ---- 3 往復目: 実行。ファイル数でタイムアウトを伸ばす ---------------------
    files_lua = lua_literal(targets)
    result = tr.call(
        build_chunk(
            "\n".join(
                [
                    f"local plan = {lua_literal(plan)}",
                    f"plan.bounds = {bounds_lua}",
                    f"local expected = {files_lua}",
                    "local offline = media_online()  -- 背面の REAPER は無音を書く",
                    _hook_lua(hook),
                    "local snap = render_multi_apply(plan)",
                    "local targets = render_targets()",
                    "local same = #targets == #expected",
                    "for i = 1, #expected do",
                    "  if targets[i] ~= expected[i] then same = false end",
                    "end",
                    "if not same then",
                    "  render_multi_restore(snap)",
                    '  error("書き出し先が直前に変わりました。もう一度呼んでください", 0)',
                    "end",
                    *_run_lines("render_multi_restore(snap)"),
                    "local infos = arr({})",
                    "for i, p in ipairs(expected) do infos[i] = rendered_info(p) or {} end",
                    "return { render_ms = ms, infos = infos, bounds = plan.bounds,",
                    "  offline = offline, hook = hook.result }",
                ]
            )
        ),
        undo=None,
        timeout=timeout * max(1, math.ceil(len(targets) / 8)),
    )

    infos = list(result.get("infos") or [])
    files: list[dict[str, Any]] = []
    missing: list[str] = []
    for i, m in enumerate(matched):
        path = Path(m["file"])
        if not path.exists() or path.stat().st_size == 0:
            missing.append(m["file"])
            continue
        info = infos[i] if i < len(infos) and isinstance(infos[i], dict) else {}
        row: dict[str, Any] = {"file": m["file"]}
        if m.get("track") is not None:
            row["track"] = m["track"]
        if m.get("region") is not None:
            row["region"] = m["region"]
        row.update(
            {
                "bytes": path.stat().st_size,
                "seconds": info.get("seconds"),
                "channels": info.get("channels"),
                "samplerate": info.get("samplerate"),
            }
        )
        files.append(row)
    if missing:
        raise ValueError(
            "レンダは実行されましたが、書かれていない（または空の）ファイルがあります:\n  "
            + "\n  ".join(missing)
        )

    for row in files:
        if wanted:
            row["analysis"] = _measure_file(tr, row["file"], wanted)

    out: dict[str, Any] = {
        "files": files,
        "count": len(files),
        "overwritten": len(existing),
        "render_ms": round(float(result.get("render_ms") or 0.0), 1),
    }
    _judge(out, files, wanted, checks)
    add_offline_warning(out, result.get("offline"))
    if hook:
        out["hook"] = result.get("hook")
    return out


_WILDCARD_RE = re.compile(r"\$[A-Za-z]*")


def _name_pattern(name: Any, *, regions: bool, stems: bool) -> str:
    """ファイル名の付け方。REAPER のワイルドカードのうち、結果を先に計算できるものだけ通す。

    書く前に「できるはずのファイル」と突き合わせる（``_match_targets``）ので、
    ``$date`` のようにこちらで計算できないものは受けない。
    """
    allowed = [w for w, on in (("$region", regions), ("$track", stems), ("$project", True)) if on]
    if name is None:
        return "-".join(w for w in allowed if w != "$project")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f'name は "SE_$region" のように指定してください（使えるのは {" / ".join(allowed)}）')
    text = name.strip()
    unknown = [w for w in _WILDCARD_RE.findall(text) if w not in allowed]
    if unknown:
        raise ValueError(
            f"name で使えないワイルドカードがあります: {', '.join(unknown)}"
            f"（この書き出しで使えるのは {' / '.join(allowed)}）"
        )
    _check_name(_WILDCARD_RE.sub("x", text), "書き出すファイル")
    if re.search(r"\.(wav|mp3|flac|ogg|aiff?|opus|m4a)$", text, flags=re.IGNORECASE):
        raise ValueError("name に拡張子は書かないでください（プロジェクトのレンダ設定で決まります）")
    return text


def _match_targets(
    targets: list[str], expected: list[dict[str, Any]], directory: str
) -> list[dict[str, Any]]:
    """REAPER が言うファイルと、こちらが期待するファイルを 1 対 1 で突き合わせる。"""
    want = {e["stem"].lower(): e for e in expected}
    matched: list[dict[str, Any]] = []
    unknown: list[str] = []
    for t in targets:
        p = PurePath(t)
        e = want.pop(p.stem.lower(), None)
        if e is None or not _same_path(str(p.parent), directory):
            unknown.append(t)
            continue
        matched.append({**e, "file": t})
    if unknown or want:
        lines = []
        if unknown:
            lines.append("REAPER が書こうとしている（期待していない）: " + ", ".join(unknown))
        if want:
            lines.append("期待したのに無い: " + ", ".join(e["stem"] for e in want.values()))
        raise ValueError(
            "書き出すファイルが期待と合いません。何も書いていません。\n  "
            + "\n  ".join(lines)
            + "\n同じ名前のトラック・リージョンが無いか、"
            "プロジェクトのレンダ設定（出力フォーマット）を確認してください"
        )
    return matched
