"""Study uses closed one-minute bars. No broker session or trading callbacks."""
from datetime import datetime, timedelta
from types import SimpleNamespace as Row

import pytest

from app.research.study_session import IST, MINUTE, analyze


START = datetime(2026, 12, 24, 12, 5, tzinfo=IST)
ENTRY = START + 35*MINUTE + timedelta(seconds=2)


def candles(breakout=25302.60, follow=25316.0):
    rows = [Row(timestamp=START+i*MINUTE, open=25317, high=25343.65,
                low=25307.50, close=25317) for i in range(40)]
    rows[34].close = breakout
    rows[34].low = min(rows[34].low, breakout)
    rows[34].high = max(rows[34].high, breakout)
    rows[39].close = follow
    rows[39].low = min(rows[39].low, follow)
    return rows


def feature(at):
    return Row(snapshot_time=at, spot_ltp=25317, pcr_oi=1.21, rsi14=51.5,
               vix_snapshot=13.25, atm_ce_iv=0, atm_pe_iv=None, atm_straddle_val=254,
               atm_strike=25300)


def position(side="PE"):
    return Row(id=1, strategy_name="AFTERNOON_CONTINUATION", symbol="sample",
               option_type=side, entry_time=ENTRY, exit_time=ENTRY+6*MINUTE,
               entry_price=100.00, exit_price=90.00, net_pnl=-560.00,
               exit_reason="SL", exit_fill_source="LTP_GAP", entry_fill_source="ASK")


def test_dec24_trade_with_gap_and_later_snapshot():
    earlier = ENTRY-5*MINUTE+timedelta(seconds=16)
    later = ENTRY+timedelta(seconds=16)
    result = analyze(START, 40, candles(), [feature(earlier), feature(later)], [position()],
                     [(START+15*MINUTE, START+16*MINUTE)])
    trade, = result["trades"]
    assert trade["before"]["time"] == earlier
    assert trade["before"]["ce_iv"] is None
    assert trade["event"]["kind"] == "Bear"
    assert trade["event"]["level"] == 25307.5
    assert trade["event"]["confirmed"] == START+40*MINUTE
    assert trade["event"]["quality"] == "gap"
    assert trade["net"] == -560.00 and trade["fill"] == "LTP_GAP"


def test_bull_trap_only_matches_call():
    result = analyze(START, 40, candles(25344), [], [position(), position("CE")], None)
    put, call = result["trades"]
    assert put["event"] is None and put["before"] is None
    assert call["event"]["kind"] == "Bull"
    assert call["event"]["level"] == 25343.65
    assert call["event"]["quality"] == "unchecked"


@pytest.mark.parametrize("breakout,follow", [(25307.5, 25312), (25343.65, 25310),
                                             (25302, 25300), (25302, 25350)])
def test_touch_or_no_return_is_not_a_trap(breakout, follow):
    assert not analyze(START, 40, candles(breakout, follow), [], [], [])["events"]


@pytest.mark.parametrize("fault", ["absent", "invalid", "nan"])
def test_bad_minute_blocks_pattern_and_session_mean(fault):
    bars = candles()
    if fault == "absent":
        bars.pop(2)
    else:
        bars[2].high = 0 if fault == "invalid" else float("nan")
    result = analyze(START, 40, bars, [feature(ENTRY)], [], [])
    assert result["missing"] == [START + 2*MINUTE]
    assert result["snapshots"][0]["mean"] is None
    assert result["session_mean"] is None and not result["events"]


def test_unclosed_return_excluded():
    result = analyze(START, 39, candles(), [], [position()], [])
    assert not result["events"] and not result["trades"][0]["event"]


def test_mean_uses_only_completed_minutes_and_agrees_at_close():
    rows = candles()
    times = [START, START+MINUTE, START+40*MINUTE]
    result = analyze(START, 40, rows, list(map(feature, times)), [], [])
    a, b, c = result["snapshots"]
    assert a["mean"] is None
    assert b["mean"] == pytest.approx((25343.65+25307.50+25317)/3)
    assert c["mean"] == result["session_mean"]


def test_empty_session():
    result = analyze(START, 0, [], [], [], None)
    assert result["session_mean"] is None
    assert not result["events"] and result["gaps"] is None
