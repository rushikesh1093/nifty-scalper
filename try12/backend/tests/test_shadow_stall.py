"""Synthetic recorded ticks and a temporary Shadow ledger only."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import update

from app.core.trading_params import TradingParams
from app.db.models.paper_trade import PaperPosition
from app.services.trading import fills
from scripts import shadow_stall as obs
from tests.helpers import add_position, get_position, position_fields

START = datetime(2026, 12, 23, 7, 0, tzinfo=timezone.utc)
MIN = timedelta(minutes=1)
P = TradingParams(forward_trio=True)


def position(**kw):
    return SimpleNamespace(**position_fields(
        id=7, run_id="PAPER", entry_indicators={}, strategy_name=obs.PM,
        entry_time=START, gross_pnl=0, **kw
    ))


def tick(seconds, token, price, depth=65, age=0):
    ts = START + timedelta(seconds=seconds)
    return ts, token, int((ts.timestamp()-age)*1000), price, price-.1, price+.1, depth


def stream(put=False, high=130, gap=None, close=113):
    for i in range(20):
        if i == gap:
            continue
        yield tick(i*60, obs.SPOT, 25000)
        yield tick(i*60+57, obs.SPOT, 25000 + (1 if put else -1))
        yield tick(i*60+58, "OPT1", high if i == 4 else close if i == 19 else 120)
    yield tick(1201, "OPT1", 112)


@pytest.mark.parametrize("put", [True, False])
def test_exact_gate_and_first_fill(put):
    pos = position(option_type="PE" if put else "CE")
    before = vars(pos).copy()
    result = obs.observe(pos, START+21*MIN, stream(put), P)
    assert result["signal"]["time"] == (START+20*MIN).isoformat()
    e = result["experiment"]
    assert e["source"] == "BID" and e["fill"] == fills.floor_tick(111.9*(1-P.quote_slippage_pct/100))
    assert e["net"] == fills.liquidation_totals(pos, e["fill"], P)[3]
    assert vars(pos) == before


@pytest.mark.parametrize("args", [dict(high=129.95), dict(gap=9), dict(close=120), dict(put=True)])
def test_required_conditions(args):
    r = obs.observe(position(), START+20*MIN+timedelta(seconds=10), stream(**args), P)
    assert not r["signal"]
    assert r["missing_minutes"] == int("gap" in args)


def test_intraminute_high_and_newer_peak():
    rows = list(stream(high=129))
    rows.insert(2, tick(57.5, "OPT1", 142))
    assert not obs.observe(position(), START+21*MIN, rows, P)["signal"]
    rows.insert(18, tick(359, "OPT1", 131))
    rows.sort()
    assert not obs.observe(position(), START+21*MIN, rows, P)["signal"]


def test_no_late_thin_or_prior_quote():
    rows = list(stream())[:-1] + [
        tick(1201, "OPT1", 114, depth=64),
        tick(1202, "OPT1", 115, age=3),
        tick(1261, "OPT1", 118),
    ]
    r = obs.observe(position(), START+22*MIN, rows, P)
    assert r["signal"] and not r["experiment"]
    rows.insert(-1, tick(1204, "OPT1", 117))
    assert obs.observe(position(), START+22*MIN, rows, P)["experiment"]["bid"] == 116.9


def test_paper_close_wins_tie(monkeypatch):
    monkeypatch.setattr(obs, "ticks", lambda *args: stream())
    pos = position()
    first = obs.compare(pos, START+21*MIN, P)
    pos.is_open = False
    pos.exit_time = START + timedelta(seconds=1201)
    pos.actual_exit, pos.net_pnl, pos.exit_reason = 112, 700, "SL"
    final = obs.compare(pos, START+22*MIN, P, first)
    assert final["actual"]["net"] == 700
    assert final["experiment"] is None and final["delta"] is None


async def test_persistence_and_scope(runtime_ctx, sqlite_db, tmp_path, monkeypatch):
    path = tmp_path / "study.json"
    await obs.refresh(runtime_ctx, path, START-MIN)
    for extra in ({"entry_indicators":{"trial_retry":True}}, {"strategy_name":"MOMENTUM_BURST"},
                  {"underlying":"BANKNIFTY"}, {"run_id":"OTHER"}, {}):
        pid = await add_position(sqlite_db, **dict({"entry_time":START, "strategy_name":obs.PM,
                                                   "run_id":"PAPER"}, **extra))
    monkeypatch.setattr(obs, "ticks", lambda *args: stream())
    before = await get_position(sqlite_db, pid)
    state = await obs.refresh(runtime_ctx, path, START+21*MIN)
    assert len(state["recent"]) == 1
    row = state["recent"][0]
    assert row["id"] == pid and row["actual"] is None and row["experiment"]
    after = await get_position(sqlite_db, pid)
    for col in PaperPosition.__table__.columns:
        assert getattr(before, col.name) == getattr(after, col.name)
    async with sqlite_db() as db:
        await db.execute(update(PaperPosition).where(PaperPosition.id == pid).values(
            is_open=False, exit_time=START+23*MIN, actual_exit=101, net_pnl=-5, exit_reason="SL"))
        await db.commit()
    monkeypatch.setattr(obs, "ticks", lambda *args: pytest.fail("Frozen fill was replayed"))
    for offset in [25, 30]:
        saved = await obs.refresh(runtime_ctx, path, START+offset*MIN)
        paired, = saved["recent"]
        assert paired["final"] and paired["actual"]["net"] == -5
        assert paired["delta"] == round(row["experiment"]["net"]+5, 2)
