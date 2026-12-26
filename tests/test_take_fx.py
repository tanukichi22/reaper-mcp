"""アイテム（テイク）の FX。"""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("lupa", reason="lupa（組み込み Lua）が必要")

from reaper_mcp.ops import chain as chain_ops  # noqa: E402
from reaper_mcp.ops import fx as fx_ops  # noqa: E402
from reaper_mcp.ops import item as item_ops  # noqa: E402
from reaper_mcp.ops import snapshot as snapshot_ops  # noqa: E402
from reaper_mcp.server import build_server  # noqa: E402
from reaper_mcp.transport.base import LuaError  # noqa: E402
from tests.fakes import FakeTransport  # noqa: E402
from tests.test_bridge_lua import Bridge, BridgeTransport, _tracks  # noqa: E402


@pytest.fixture
def se(tmp_path) -> Bridge:
    bridge = Bridge(tmp_path)
    track = bridge.add_track("SE")
    for i in range(2):
        path = bridge.add_media(f"D:/hit{i}.wav", length=1.0)
        bridge.add_audio_item(track, i * 2.0, 1.0, path)
    return bridge


def guid(bridge, i):
    return str(_tracks(bridge)[0]["items"][i + 1]["guid"])


def listed(bridge):
    rows = item_ops.list_items(BridgeTransport(bridge), "SE")["items"]
    return [[f["name"] for f in r.get("fx", [])] for r in rows]


def test_only_that_item_gets_it(se: Bridge):
    result = fx_ops.add_fx(BridgeTransport(se), None, "ReaEQ", item=guid(se, 1))
    (row,) = result["fx"]
    assert (row["track"], row["item"], row["take"]) == ("SE", guid(se, 1), "hit1.wav")
    assert listed(se) == [[], ["VST: ReaEQ (Cockos)"]]
    assert _tracks(se)[0]["fx"] is None or len(_tracks(se)[0]["fx"]) == 0, "トラックには挿さない"


def test_reaeq_bands_work_without_the_track_only_api(se: Bridge):
    tr = BridgeTransport(se)
    row = fx_ops.add_fx(tr, "SE", "ReaEQ", item=0, params={"freq_high_pass_5": "80Hz"})["fx"][0]
    assert row["applied"][0]["effective"] is False
    on = fx_ops.set_fx(tr, "SE", "ReaEQ", item=0, params={"high_pass_5_enabled": True, "freq_high_pass_5": "120Hz"})
    enabled, freq = on["fx"][0]["params"]
    assert enabled["value"] == "Enabled" and "effective" not in freq
    assert freq["value"].startswith("120")
    on_track = fx_ops.add_fx(tr, "SE", "ReaEQ")["fx"][0]
    assert [p.get("key") for p in on_track["params"]] == [p.get("key") for p in row["params"]]


def test_reorder_bypass_and_delete(se: Bridge):
    tr = BridgeTransport(se)
    fx_ops.add_fx(tr, "SE", ["ReaEQ", "ReaComp"], item=[0, 1])
    moved = fx_ops.set_fx(tr, None, "ReaComp", item=guid(se, 0), at=0, enabled=False)["fx"][0]
    assert moved["index"] == 0 and moved["enabled"] is False
    fx = item_ops.list_items(tr, "SE")["items"][0]["fx"]
    assert [f.get("enabled") for f in fx] == [False, None]
    gone = fx_ops.set_fx(tr, "SE", "ReaEQ", item=[0, 1], delete=True)
    assert gone["count"] == 2 and [len(x) for x in listed(se)] == [1, 1]


def test_a_bad_parameter_leaves_nothing_behind(se: Bridge):
    with pytest.raises(LuaError):
        fx_ops.add_fx(BridgeTransport(se), "SE", "ReaEQ", item=[0, 1], params={"nope": 1})
    assert listed(se) == [[], []]


def test_errors_name_the_item(se: Bridge):
    with pytest.raises(LuaError, match="SE のアイテム hit0.wav（1.1.0）.*FX がありません"):
        fx_ops.set_fx(BridgeTransport(se), "SE", "ReaEQ", item=0, enabled=False)
    se.fake.add_empty_item(_tracks(se)[0], 9.0, 1.0)
    with pytest.raises(LuaError, match="空なので FX を挿せません"):
        fx_ops.add_fx(BridgeTransport(se), "SE", "ReaEQ", item=2)


def test_saved_chain(se: Bridge):
    tr = BridgeTransport(se)
    fx_ops.add_fx(tr, "SE", ["ReaEQ", "ReaComp"])
    chain_ops.save_chain(tr, "SE", "hit")
    result = chain_ops.add_chain(tr, None, "hit", item=guid(se, 0))
    assert result["count"] == 2 and [len(x) for x in listed(se)] == [2, 0]


@pytest.mark.parametrize("call", [
    lambda t: fx_ops.add_fx(t, None, "ReaEQ"), lambda t: fx_ops.set_fx(t, None, "ReaEQ", enabled=True),
    lambda t: chain_ops.add_chain(t, None, "x")])
def test_needs_a_target(call):
    with pytest.raises(ValueError, match="track か item"):
        call(FakeTransport())


def test_old_snapshots_without_the_take_list(se: Bridge):
    old = {"guid": "g", "name": "a", "take_count": 2}
    new = {**old, "takes": [{"index": 0}, {"index": 1}]}
    assert snapshot_ops._diff_items([old], [new], snapshot_ops._Capped()) == {}


def test_tools_pass_the_item(monkeypatch):
    seen = []
    for module, name in ((fx_ops, "add_fx"), (fx_ops, "set_fx"), (chain_ops, "add_chain")):
        monkeypatch.setattr(module, name, lambda *a, _n=name, **k: seen.append((_n, a[1], k["item"])) or {})
    server = build_server(FakeTransport())
    asyncio.run(server.call_tool("add_fx", {"item": "{g}", "fx": "ReaEQ"}))
    asyncio.run(server.call_tool("add_fx", {"item": "{g}", "chain": "x"}))
    asyncio.run(server.call_tool("set_fx", {"track": "SE", "item": 0, "fx": "ReaEQ", "enabled": False}))
    assert seen == [("add_fx", None, "{g}"), ("add_chain", None, "{g}"), ("set_fx", "SE", 0)]
