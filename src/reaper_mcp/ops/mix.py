"""MIX 解析の入力解決。ステムの生成は render に限定する。"""
from pathlib import Path

from ..analysis import missing_dependency
from .analyze import _resolve, _source_spec, _window


def _measure(tr, name, sources, rng, **kwargs):
    reason = missing_dependency()
    if reason:
        raise ValueError("MIX 解析には numpy と soundfile が必要です。" + reason)
    from ..analysis import mix

    paths = []
    for source in sources:
        spec = _source_spec(source, "source")
        if spec["kind"] != "file":
            if len(sources) == 1:
                row = _resolve(tr, [spec])[0]
                first, last, notes = _window(row, rng)
                result = getattr(mix, name)(row["file"], start=first, stop=last, **kwargs)
                result.update(source_offset=first, notes=notes)
                return result
            raise ValueError("同じ開始位置のステムを render で書き出し、ファイルパスを渡してください")
        if Path(spec["path"]).is_absolute():
            paths.append(spec["path"])
        else:
            paths.append(_resolve(tr, [spec])[0]["file"])
    start, stop = rng or (0, None)
    return getattr(mix, name)(*paths, start=start, stop=stop, **kwargs)


def analyze_track(tr, source, *, range=None):
    return _measure(tr, "analyze_track", [source], range)


def analyze_masking(tr, source_a, source_b, *, range=None, threshold_db=45):
    return _measure(tr, "analyze_masking", [source_a, source_b], range, threshold_db=threshold_db)


def analyze_stereo(tr, source, *, range=None):
    return _measure(tr, "analyze_stereo", [source], range)


def analyze_dynamics(tr, source, *, range=None):
    return _measure(tr, "analyze_dynamics", [source], range)


def detect_clipping(tr, source, *, range=None, threshold=0.999, min_run=1):
    return _measure(tr, "detect_clipping", [source], range, threshold=threshold, min_run=min_run)
