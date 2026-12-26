"""Offline forward-evidence regression tests. All ledgers are disposable."""
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.core.trading_params import TradingParams
from app.research import budget_model as model, option_archive as archive
from app.services.trading import fills, risk_state
from scripts import intelligence, intel_analysis
from scripts.forward_trial import retry_signal
from tests.helpers import run

AT = datetime(2026, 12, 21, 10, tzinfo=archive.IST)


def test_rotating_universe_and_held_contract_gap(monkeypatch):
    monkeypatch.setattr(intelligence, "EXPECTED_CONTRACTS", 2)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(intel_analysis.DDL)
        for i, tokens in enumerate([("1", "2"), ("1", "2"), ("2", "3")]):
            at = AT + timedelta(minutes=i)
            for token in tokens:
                tick = dict(ts=at.isoformat(), ltp=100, best_bid=99, best_ask=101)
                if i == 1 and token == "1":
                    tick = {}
                contract = ("NIFTY", token, "2026-12-29", 22000, "CE", 65)
                intel_analysis.record(db, [intel_analysis.sample(at, contract, tick, 22000)])
        trade = dict(id="T", entry=AT.isoformat(), exit=at.isoformat(), token="1")
        report = {"Original": {"trades": [trade]}}
        c = intelligence.session_coverage(db, at, report)
        assert c["minutes_with_quotes"] == 3 and c["complete_minutes"] == 2
        assert c["contracts"]["1"] == {"expected_minutes": 2, "valid_minutes": 1}
        assert ["Original", "T", "missing contract minute"] in c["trade_gaps"]


def test_archive_preserves_selected_tick_evidence():
    agg = archive._Agg()
    for second, bid in [(2, 99), (20, 100), (45, 110)]:
        ts = AT + timedelta(seconds=second)
        agg.add("7", "NIFTY29DEC2622000CE", "NFO", ts, 100, bid, 101, 1, 2,
                int(ts.timestamp()*1000), second, second+1)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(archive.SCHEMA)
        archive.write_day(db, str(AT.date()), agg, "test")
        row = db.execute("select bid, received_at, exchange_ts, bid_qty, ask_qty "
                         "from opt_min join opt_quote_evidence using(token,minute)").fetchone()
        ts = AT + timedelta(seconds=20)
        assert row == (100, ts.astimezone(timezone.utc).isoformat(),
                       int(ts.timestamp()*1000), 20, 21)


@pytest.mark.parametrize("change", [
    {"best_ask": 102}, {"best_bid": 80}, {"ltp": 0}, {"ts": "invalid"},
    {"ts": (AT - timedelta(seconds=1)).isoformat()}, {"exchange_ts": 0},
])
def test_final_quote_must_match_reservation(change):
    p = TradingParams()
    first = dict(ts=AT.isoformat(), exchange_ts=AT.timestamp()*1000,
                 best_bid=100, best_ask=101, ltp=100)
    price, _ = fills.entry_fill(100, 100, 101, 0, p)
    valid = fills.unchanged_entry_quote
    assert valid(first, first, 0, price, 65, p)
    assert not valid(first, first, 61, price, 65, p)
    assert not valid(first, dict(first, **change), 0, price, 65, p)


def test_mark_never_uses_separate_ltp(runtime_ctx, fake_redis):
    fake_redis.put_tick("X", 100, bid=99, ask=101)
    fake_redis.fail_ltp = True
    pos = SimpleNamespace(id=12, token="X", actual_entry=110, lot_size=65,
                          quantity=65, lots=1, brokerage=20, partial_closed=False,
                          gross_pnl=0, statutory_charges=0)
    price, degraded, source, _ = run(risk_state._mark(pos))
    p = runtime_ctx.params.current()
    assert not degraded and source == "BID"
    assert price == fills.exit_fill(100, 100, 99, 101, 0, "TIME", p)[0]
    gross, fees, tax, net = fills.liquidation_totals(pos, price, p)
    assert fees == 40
    assert tax == fills.statutory_charges(110*65, price*65, 40, p)
    assert net == round(gross - fees - tax, 2)


@pytest.mark.parametrize("clamp,code,ok,expected", [
    ("max_risk_per_trade", "SIZED_TO_ZERO", True, True),
    ("max_risk_per_trade", "DAILY_LOSS_CAP", True, False),
    ("max_risk_per_trade", "SIZED_TO_ZERO", False, False),
    ("capital", "SIZED_TO_ZERO", True, False),
])
def test_trial_retry_parity(clamp, code, ok, expected):
    from dataclasses import dataclass

    @dataclass
    class Signal:
        indicators: dict
        strategy_name: str = "MOMENTUM_BURST"
        sl_pct: float = .2
        underlying: str = "NIFTY"

    sig = Signal({})
    paper = retry_signal(sig, "SIZING", code, {"binding_clamp": clamp},
                         SimpleNamespace(data_ok=ok, vol="NORMAL"))
    event = dict(name=sig.strategy_name, at="12:00", data_ok=ok, vol="NORMAL")
    first = dict(at="12:00", strategy=sig.strategy_name, stage="SIZING",
                 original_stop=.2, code=code, binding_clamp=clamp)
    assert bool(paper) == model.eligible_retry(event, first) == expected
    assert not model.eligible_retry(event, dict(first, at="11:59"))


def test_delayed_squareoff_is_not_on_time():
    cutoff = AT.replace(hour=15, minute=15)
    assert model.exit_evidence(cutoff, "EOD")["exit_timing"] == "ON_TIME"
    late = model.exit_evidence(cutoff + timedelta(minutes=14), "EOD_DELAYED")
    assert late["exit_timing"] == "DELAYED" and late["exit_delay_seconds"] == 840
    assert model.exit_evidence(AT, "DATA_END")["exit_timing"] == "MISSING"


def test_missing_cutoff_bar_keeps_late_price_separate(monkeypatch):
    from scripts.strategy_lab import pack

    event = dict(name="MOMENTUM_BURST", idx=0,
                 plan=dict(strategy="MOMENTUM_BURST", side="BUY",
                           spot_entry=22000, spot_stop=21900))
    bar = dict(open=22000, high=22001, low=21999, close=22000)
    session = SimpleNamespace(candles=[
        dict(bar, timestamp=AT.replace(hour=15, minute=m)) for m in (14, 29)
    ])
    contract = SimpleNamespace(expiry=AT.date(), strike=22000)
    monkeypatch.setattr(model, "quote", lambda *args: (100, 99, 101))
    end, reason, *_ = model.walk(event, session, [], contract, 80, .2, .01, TradingParams())
    assert reason == "EOD_DELAYED" and end.minute == 29
    trade = dict(net=-10, brokerage=0, statutory=0, **model.exit_evidence(end, reason))
    report = pack("trial", "baseline", 80000, [trade], [])
    assert report["stats"]["net"] == -10
    assert report["unverified_exits"] == 1 and report["on_time_stats"]["trades"] == 0


def test_partial_flat_entry_brokerage_tax_counted_once():
    p = TradingParams()
    partial_tax = fills.statutory_charges(6500, 7150, 40, p)
    pos = SimpleNamespace(actual_entry=100, lot_size=65, quantity=65, lots=1,
                          partial_closed=True, brokerage=40, gross_pnl=650,
                          statutory_charges=partial_tax)
    gross, fees, taxes, net = fills.liquidation_totals(pos, 90, p)
    assert gross == 0 and fees == 60
    assert taxes == round(partial_tax + fills.statutory_charges(6500, 5850, 20, p), 2)
    assert net == round(-fees - taxes, 2)
