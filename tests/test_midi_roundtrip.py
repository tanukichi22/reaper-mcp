"""`write_midi` → `read_midi` の往復をランダムなノート列で回す。

**MIDI の読み書きで一番大事なのはこの 1 本**。
ピッチ変換・PPQ 変換・テンポマップ解決・MBT 表記・JSON エンコードが
どれか 1 つでも狂えばここで落ちる。

手書きのケースより乱数のほうがはるかに強い場所なので、
`hypothesis` を使うのはこの 1 箇所だけにする。

**比較は tick 単位**。REAPER の take は 1/960 QN 刻みなので、
秒で厳密一致を求めると丸めで落ちる。
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

lupa = pytest.importorskip("lupa", reason="lupa（組み込み Lua）が必要")
hypothesis = pytest.importorskip("hypothesis", reason="hypothesis が必要")

from hypothesis import HealthCheck, given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from reaper_mcp.core.units import parse_note  # noqa: E402
from reaper_mcp.ops import midi as midi_ops  # noqa: E402
from tests.fakes import FakeTransport  # noqa: E402
from tests.test_bridge_lua import Bridge  # noqa: E402

#: fake の既定は 120bpm 4/4。1 QN = 0.5 秒、1 拍 = 960 tick。
TICKS_PER_QN = 960
SECONDS_PER_QN = 0.5
BEATS_PER_BAR = 4


def _mbt(ticks: int) -> str:
    """プロジェクト先頭からの tick を "小節.拍.tick" にする（どちらも 1 始まり）。"""
    beat, tick = divmod(ticks, TICKS_PER_QN)
    bar, beat = divmod(beat, BEATS_PER_BAR)
    return f"{bar + 1}.{beat + 1}.{tick}"


def _ticks(mbt: str) -> int:
    bar, beat, tick = (int(part) for part in mbt.split("."))
    return ((bar - 1) * BEATS_PER_BAR + (beat - 1)) * TICKS_PER_QN + tick


notes = st.lists(
    st.fixed_dictionaries(
        {
            "start_ticks": st.integers(min_value=0, max_value=32 * BEATS_PER_BAR * TICKS_PER_QN),
            "len_ticks": st.integers(min_value=1, max_value=4 * TICKS_PER_QN),
            "pitch": st.integers(min_value=0, max_value=127),
            "vel": st.integers(min_value=1, max_value=127),
            "chan": st.integers(min_value=1, max_value=16),
        }
    ),
    min_size=1,
    max_size=12,
)


def _key(note: dict) -> tuple:
    return (note["pitch"], note["start_ticks"], note["len_ticks"], note["vel"], note["chan"])


@settings(
    max_examples=60,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(generated=notes)
def test_write_then_read_returns_the_same_notes(generated):
    with tempfile.TemporaryDirectory() as tmp:
        bridge = Bridge(Path(tmp))
        bridge.add_track("Bass")

        payload = [
            {
                "note": n["pitch"],
                "start": _mbt(n["start_ticks"]),
                "len": n["len_ticks"] * SECONDS_PER_QN / TICKS_PER_QN,
                "vel": n["vel"],
                "chan": n["chan"],
            }
            for n in generated
        ]

        fake = FakeTransport()
        midi_ops.write_midi(fake, "Bass", payload, at="bar 1")
        written = bridge.round_trip(fake.last_lua, fake.last_undo)
        assert written["ok"] is True, written.get("error")
        assert written["result"]["count"] == len(generated)

        fake = FakeTransport()
        midi_ops.read_midi(fake, "Bass")
        obj = bridge.round_trip(fake.last_lua, fake.last_undo)
        assert obj["ok"] is True, obj.get("error")

        items = obj["result"]["items"]
        assert len(items) == 1
        assert items[0]["outside_item"] == 0, "書いた音がアイテムの外に出ている"

        read_back = [
            {
                "pitch": parse_note(note["note"]),
                "start_ticks": _ticks(note["start"]),
                "len_ticks": round(note["len"] / SECONDS_PER_QN * TICKS_PER_QN),
                "vel": note["vel"],
                "chan": note["chan"],
            }
            for note in items[0]["notes"]
        ]

        assert sorted(map(_key, read_back)) == sorted(map(_key, generated))


@settings(max_examples=30, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    pitches=st.lists(st.integers(min_value=0, max_value=127), min_size=1, max_size=6, unique=True)
)
def test_a_chord_round_trips(pitches):
    """和音は 1 つの start を共有する。読むと同じ start のノートが並ぶ。"""
    with tempfile.TemporaryDirectory() as tmp:
        bridge = Bridge(Path(tmp))
        bridge.add_track("Keys")

        fake = FakeTransport()
        midi_ops.write_midi(fake, "Keys", [{"note": pitches, "len": "1 bar"}], at="bar 3")
        assert bridge.round_trip(fake.last_lua, fake.last_undo)["ok"] is True

        fake = FakeTransport()
        midi_ops.read_midi(fake, "Keys")
        result = bridge.round_trip(fake.last_lua, fake.last_undo)["result"]

        read_notes = result["items"][0]["notes"]
        assert sorted(parse_note(n["note"]) for n in read_notes) == sorted(pitches)
        assert {n["start"] for n in read_notes} == {"3.1.0"}
        assert all(n["len"] == pytest.approx(2.0) for n in read_notes)
