from unittest.mock import Mock

import pytest

from app.research.budget_model import _ranked_contracts
from scripts import strategy_lab as lab


@pytest.mark.parametrize(
    "reason", ["NO_CONTRACT", "DAILY_LOSS_CAP", "RR_INSUFFICIENT", "COSTS_EXCEED_EDGE"]
)
def test_rejection_does_not_relax_limits(reason):
    fallback = Mock()
    assert list(_ranked_contracts([], {"result": reason}, fallback, ())) == []
    fallback.assert_not_called()


def test_exhaust_originals_first():
    fallback = Mock(return_value=["extra"])
    result = {"result": "NO_CONTRACT"}
    ranked = _ranked_contracts(["first", "second"], result, fallback, ())
    assert next(ranked) == "first"
    result["result"] = "SIZED_TO_ZERO"
    assert next(ranked) == "second"
    fallback.assert_not_called()
    assert next(ranked) == "extra"
    assert result["fallback_reason"] == "SIZED_TO_ZERO"


@pytest.mark.parametrize("experiment", ["fallback", "momentum_fallback"])
def test_fallback_preserves_shared_fills(experiment):
    data = lab.calculate(lab.Study(experiment=experiment))
    for a, b in zip(data["results"][:2], data["results"][2:], strict=True):
        assert a["book"] == b["book"]
        old = {(t["at"], t["strategy"]): t for t in a["rows"]}
        assert len(old) == (191 if a["book"] == "current" else 204)
        assert sum(bool(r.get("fallback_reason")) for r in b["rows"]) > 0
        for r in b["rows"]:
            key = r["at"], r["strategy"]
            if key in old:
                assert not r.get("fallback_reason")
                assert all(
                    old[key][k] == r[k]
                    for k in ("strike", "expiry", "buy", "sell", "net", "exit_time")
                )
            if r.get("fallback_reason"):
                if experiment == "momentum_fallback":
                    assert r["strategy"] == lab.MOM
                assert any(
                    c.get("fallback") and c["strike"] == r["strike"]
                    for c in r["choices"]
                )
                assert r["fallback_reason"] in ("SIZED_TO_ZERO", "STRATEGY_RISK_LIMIT")
                assert r["planned"] <= (1200 if r["strategy"] == lab.PM else 1600)
