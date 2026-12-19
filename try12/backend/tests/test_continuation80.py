from datetime import date, timedelta

from app.research import frequency80 as f
from app.research.continuation80 import EMA, PM, Rules, plans
from app.research.walkforward import PromotionCriteria, classify_status
from app.services.metrics import strategy_evidence, strategy_report
from app.services.trading import risk_gate
from app.services.trading.no_trade import ReasonCode
from tests.test_evidence_gates import _refusal
from tests.test_expansion80 import event


def losses(n):
    return [
        {
            "strategy": PM,
            "trading_day": (date(2026, 12, 14) + timedelta(days=i)).isoformat(),
            "entry_time": "13:35",
            "r_net": -1.0,
        }
        for i in range(n)
    ]


def test_one_loss_is_insufficient_even_when_interval_wholly_negative():
    sample = strategy_evidence.evaluate(losses(1))[PM]
    assert sample["stats"]["expectancy_ci95"] == (-1, -1)
    assert sample["status"] == "INSUFFICIENT_EVIDENCE"
    assert classify_status(sample["stats"], 0.2, 1, 0)[0] == "INSUFFICIENT_EVIDENCE"


def test_block_requires_minimum_valid_trades_and_matches_replay():
    check = f.cached_evidence()
    n = PromotionCriteria().min_trades
    rows = losses(n)
    invalid = dict(rows[-1], r_net=None)
    assert (
        strategy_evidence.evaluate([*rows[:-1], invalid])[PM]["status"]
        == "INSUFFICIENT_EVIDENCE"
    )
    assert check(rows[:-1], {}) == {}
    assert check(rows, {})[PM]["status"] == "DISABLED_FOR_RESEARCH"
    assert strategy_evidence.evaluate(rows)[PM]["status"] == "DISABLED_FOR_RESEARCH"
    custom = PromotionCriteria(min_trades=3)
    assert (
        strategy_evidence.evaluate(rows[:2], custom)[PM]["status"]
        == "INSUFFICIENT_EVIDENCE"
    )
    assert (
        strategy_evidence.evaluate(rows[:3], custom)[PM]["status"]
        == "DISABLED_FOR_RESEARCH"
    )


def test_real_risk_gate_allows_next_session_after_one_loss(
    runtime_ctx, sqlite_db, monkeypatch
):
    monkeypatch.setattr(risk_gate, "_evidence_cache", {})
    ledger = losses(1)

    async def load(db, run_id):
        return ledger

    monkeypatch.setattr(strategy_report, "load_closed", load)
    assert _refusal(sqlite_db, runtime_ctx, PM, evidence_auto_block=True) is None
    assert list(risk_gate._evidence_cache.values()) == [{PM: "INSUFFICIENT_EVIDENCE"}]
    ledger = losses(100)
    risk_gate._evidence_cache.clear()
    blocked = _refusal(sqlite_db, runtime_ctx, PM, evidence_auto_block=True)
    assert blocked is not None and blocked.code == ReasonCode.EVIDENCE_BLOCKED


def test_ema_confirmation_and_pm_stop_require_eligible_bars():
    e = event(EMA, "12:45")
    pm = dict(event(PM, "13:45", "SELL"), high10=22530, once=True)
    pm["signal"]["min_spot_risk"] = 20
    assert plans([e, pm], Rules()) == []
    selected = plans([pm, e], Rules("normal_pm", "quiet_swing"))
    assert [t["plan"]["spot_stop"] for t in selected] == [22476, 22531]
    assert not plans(
        [dict(pm, vol="HIGH"), dict(e, vol="HIGH")], Rules("normal_pm", "quiet_swing")
    )
    assert not plans([dict(pm, opening=22525)], Rules(pm="quiet_swing"))
    assert pm["signal"]["spot_stop"] == 22550


def test_selected_portfolio_keeps_momentum_and_restricts_afternoon():
    from app.research.continuation_risk import variants
    from app.research.continuation_verify import SELECTED
    from app.research.pair_rules import MOM

    cfg = dict(variants())[SELECTED]
    assert cfg.target == 2.5 and cfg.ema_only_ranking and not cfg.cheaper_pm
    ema = event(EMA, "10:15")
    late = event(EMA, "12:45")
    momentum = event(MOM, "12:30")
    pm = event(PM, "13:35", "SELL")
    book = plans([pm, late, momentum, ema], cfg)
    assert [r["name"] for r in book] == [EMA, MOM, EMA, PM]
    assert (
        book[0]["plan"]["spot_stop"] == 22450 and book[2]["plan"]["spot_stop"] == 22476
    )
    assert book[1]["plan"] == plans([momentum], Rules())[0]["plan"]
    assert book[3]["risk_limit"] == 1200 and book[3]["first_only"]
    for regime in ("HIGH", "UNKNOWN"):
        assert not plans([dict(pm, vol=regime), dict(late, vol=regime)], cfg)
    assert len(plans([dict(pm, vol="LOW")], cfg)) == 1


def test_premium_protection_only_applies_after_trigger_and_respects_gaps(monkeypatch):
    from datetime import datetime
    from types import SimpleNamespace

    from app.research import budget_model as model
    from app.research.pair_rules import MOM

    e = event(MOM, "12:30")
    e.update(idx=0, plan=e["signal"], premium_protection=(110, 100))
    bars = [
        {
            "timestamp": datetime(2026, 12, 16, 12, 30, tzinfo=model.data.IST),
            "open": 22500,
            "low": 22495,
            "high": 22510,
            "close": 22503,
        },
        {
            "timestamp": datetime(2026, 12, 16, 12, 31, tzinfo=model.data.IST),
            "open": 22498,
            "low": 22497,
            "high": 22501,
            "close": 22500,
        },
    ]

    def quote(spot, *args):
        mid = spot - 22400
        return mid, mid - 0.1, mid + 0.1

    monkeypatch.setattr(model, "quote", quote)
    contract = SimpleNamespace(strike=22500, expiry=date(2026, 12, 22))

    def replay():
        return model.walk(
            e,
            SimpleNamespace(candles=bars),
            [],
            contract,
            90,
            0.14,
            0.0025,
            model.budget_params(80000),
        )

    end, reason, price, _ = replay()
    assert end == bars[1]["timestamp"] and reason == "SL" and price <= 98
    bars[0]["high"] = 22509
    assert replay()[1] == "DATA_END"
