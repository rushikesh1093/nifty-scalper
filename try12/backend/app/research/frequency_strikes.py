"""Separate exploratory check. Try one additional strike only after both current choices fail."""

import logging
from dataclasses import replace
from datetime import datetime
from unittest.mock import patch

from app.research import budget_model as b
from app.research import frequency80 as study
from app.research import pair80 as base
from app.research import quant_review as qr
from app.research.eight_review import save
from app.research.pair_rules import EMA, MOM
from app.research.quant_excursions import LAST, SPLIT, load

OUT = study.OUT


def additional_trades(trades):
    active = [
        t for t in trades if t["phase"] == "full" and t["variant"] == "active"
    ]
    existing = {study.key(t) for t in active if t["extra_strike"] == "none"}
    return [
        t
        for t in active
        if t["extra_strike"] == f"{EMA}+{MOM}" and study.key(t) not in existing
    ]


def fallback(original, scope):
    def contracts(e, at, expiry, iv, width, p, fraction, qty):
        if e["name"] not in scope:
            return original(e, at, expiry, iv, width, p, fraction, qty)
        extended = replace(p, max_otm_strikes=2)
        ranked = original(e, at, expiry, iv, width, extended, fraction, qty)
        atm = round(e["spot"] / 50) * 50
        # Stable partition keeps the current score order for the first two candidates.
        return sorted(ranked, key=lambda c: abs(c.strike - atm) > 50)

    return contracts


def main():
    logging.disable(logging.WARNING)
    OUT.mkdir(exist_ok=True)
    sessions = {d: v for d, v in load().items() if str(d) <= LAST}
    index = b.eight_strategy.BarIndex(
        [c for s, _ in sessions.values() for c in s.candles]
    )
    original = b.contracts
    scores, trades, decisions = [], [], []
    with (
        patch.object(b.strategies, "resample", index),
        patch.object(b, "evaluate", study.cached_evidence()),
    ):
        raw = study.scan(sessions, index)
        quotes = qr.inputs(raw)
        events = [dict(e, at=e["at"].isoformat()) for e in raw]
        for e, _, _, _ in base.screen(sessions, events):
            e["rule"] = "+".join(e["labels"])
        for phase, dates in [
            ("full", list(sessions)),
            ("retest", [d for d in sessions if str(d) >= SPLIT]),
        ]:
            for mode, scale, width in [
                ("profile", 1, 0.0025),
                ("double_spread", 1, 0.005),
                ("high_IV", 1.15, 0.0025),
                ("low_IV", 0.85, 0.0025),
                ("complete_sessions", 1, 0.0025),
            ]:
                selected = [e for e in events if e["at"][:10] >= dates[0].isoformat()]
                if mode == "complete_sessions":
                    selected = [
                        e
                        for e in selected
                        if not sessions[datetime.fromisoformat(e["at"]).date()][
                            0
                        ].missing_minutes
                    ]
                for label, scope in [
                    ("active", ()),
                    ("active", (EMA,)),
                    ("active", (MOM,)),
                    ("active", (EMA, MOM)),
                    ("normal_AM", ()),
                    ("normal_AM", (EMA, MOM)),
                    ("both_windows", ()),
                    ("both_windows", (EMA, MOM)),
                ]:
                    subset = study.subset(selected, label)
                    with patch.object(b, "contracts", fallback(original, scope)):
                        rows, log = b.run(
                            subset, sessions, base.CAPITAL, mode, scale, width
                        )
                    if label == "active" and not scope:
                        study.verify_reference(rows, phase, mode)
                        ref = rows
                    desc = {
                        "phase": phase,
                        "mode": mode,
                        "variant": label,
                        "extra_strike": "+".join(scope) or "none",
                    }
                    stats = base.stats(rows)
                    scores.append({**desc, **stats, **study.compare(rows, ref, dates)})
                    if mode == "profile":
                        trades.extend(dict(r, **desc) for r in rows)
                        decisions.extend(dict(r, **desc) for r in log)
                        print(
                            phase,
                            label,
                            desc["extra_strike"],
                            len(rows),
                            stats["net"],
                            stats["drawdown"],
                            flush=True,
                        )
                save(OUT / "strike-summary.csv", scores)
        save(OUT / "strike-trades.csv", trades)
        save(OUT / "additional-trades.csv", additional_trades(trades))
        save(OUT / "strike-decisions.csv", decisions)
        # Count matching snapshots without treating missing exits as zero.
        p = replace(b.budget_params(base.CAPITAL), max_otm_strikes=2)
        clock = b.ReplayClock(raw[0]["at"])
        archive = []
        with b.using(b.sim.research_context(clock, p)):
            for e in study.subset(events, "active"):
                if not e["chain"] or e["skip"]:
                    continue
                at = datetime.fromisoformat(e["at"])
                clock.set(at + study.ONE / 30)
                s, tail = sessions[at.date()]
                reason, choices = qr.price_event(
                    dict(e, at=at), s, p, quotes, "archive", tail
                )
                archive.append(
                    {
                        "at": at,
                        "strategy": e["name"],
                        "status": reason,
                        "admitted_steps": ",".join(str(c["step"]) for c in choices),
                        "second_only": bool(choices)
                        and all(c["step"] == 2 for c in choices),
                    }
                )
        save(OUT / "strike-recorded.csv", archive)
        print(
            "Archived opportunities",
            len(archive),
            "second only",
            sum(r["second_only"] for r in archive),
        )


if __name__ == "__main__":
    main()
