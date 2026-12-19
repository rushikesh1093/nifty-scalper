"""Replay the new rule in a disposable test process only."""

import pytest

from app.services.trading import risk_gate
from tests import historical_session as replay


@pytest.mark.parametrize("book", ["current", "trial"])
def test_pm_second(runtime_ctx, sqlite_db, monkeypatch, book):
    folder = replay.OUT / "pm_second"
    folder.mkdir(exist_ok=True)
    source = replay.OUT

    class Destination:
        def __truediv__(self, filename):
            return (folder if filename.startswith("session-") else source) / filename

    monkeypatch.setattr(replay, "OUT", Destination())
    cap = risk_gate.daily_trade_cap
    monkeypatch.setattr(
        risk_gate, "daily_trade_cap", lambda cfg, strategy_name=None: cap(cfg)
    )
    replay.test_session(runtime_ctx, sqlite_db, monkeypatch, "2026-12-16-ticks", book)
