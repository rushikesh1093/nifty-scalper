"""Offline, shared ₹80k replay for the EMA and afternoon hypotheses."""

import json
import logging
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import date
from unittest.mock import patch

from app.research import expansion80 as x
from app.research.budget_history import ROOT
from app.research.eight_review import save
from app.research.expansion_verify import reconcile
from app.research.pair_rules import EMA, MOM
from app.research.quant_excursions import SPLIT

OUT = ROOT / "continuation80"
PM = "AFTERNOON_CONTINUATION"
MID = "2024-10-23"


@dataclass(frozen=True)
class Rules:
    ema: str = "morning"
    pm: str = "off"
    target: float = 2.5
    extra: bool = False
    reclaim: bool = False
    pm_limit: int = 1600
    ema_only_ranking: bool = False
    cheaper_pm: bool = False
    pm_filter: str = ""
    pm_stop: float = 0.20
    first_only: bool = False


def plans(signals, cfg):
    """Signals are chronological. All swing levels end before the entry minute."""
    result = []
    for e in signals:
        name = e["name"]
        t = e["at"][11:16]
        if name == EMA:
            if cfg.ema == "off" or e["minutes"] != 15:
                continue
            if t >= "11:30" and cfg.ema not in (
                "extended",
                "normal_pm",
                "split",
                "structural",
                "normal",
            ):
                continue
            if (
                (t >= "11:30" or cfg.ema == "normal")
                and cfg.ema in ("normal_pm", "split", "structural", "normal")
                and e["vol"] != "NORMAL"
            ):
                continue
            original = cfg.ema in ("morning", "structural") or (
                cfg.ema == "split" and t < "11:30"
            )
            item = x.prepare(e, None if original else 5)
        elif name == PM and cfg.pm != "off":
            if cfg.pm_filter and not e[cfg.pm_filter]:
                continue
            if cfg.pm == "stagger" and not (
                e["vol"] == "LOW" or (t > "13:30" and e["vol"] == "NORMAL")
            ):
                continue
            if cfg.pm == "break" and (
                e["vol"] == "HIGH" or e["spot"] >= e["morning_low"]
            ):
                continue
            if cfg.pm.startswith("quiet") and e["vol"] not in ("LOW", "NORMAL"):
                continue
            if cfg.pm.startswith("late") and t <= "13:30":
                continue
            if cfg.pm.startswith("normal") and e["vol"] != "NORMAL":
                continue
            if cfg.pm.startswith("low") and e["vol"] != "LOW":
                continue
            stop = 10 if cfg.pm.endswith("_swing") else None
            item = x.prepare(e, stop)
            if item:
                item["risk_limit"] = cfg.pm_limit
                item["sl_pct"] = cfg.pm_stop
                item["first_only"] = cfg.first_only
            if item and cfg.reclaim:
                item["reclaim"] = e["floor"]
        elif name == MOM and "12:15" <= t <= "13:30":
            item = x.prepare(e, target=cfg.target)
        else:
            continue
        if item:
            result.append(item)
    return sorted(result, key=lambda e: (e["at"], e["name"] == PM, e["name"]))


def replay(events, sessions, cfg, mode="profile"):
    if not events:
        return [], []
    rank = x.b.contracts
    if cfg.extra:
        scope = (EMA, PM) if cfg.cheaper_pm else (EMA,)
        rank = x.cheaper_first(rank, 1, scope, extra=True)
        if cfg.ema_only_ranking:
            ranked = rank
            original = x.b.contracts

            def rank(e, *args):
                return (ranked if e["name"] in scope else original)(e, *args)

    with patch.object(x.b, "contracts", rank):
        rows, log = x.b.run(events, sessions, 80000, mode, *x.MODES[mode])
    reconcile(rows)
    return rows, log


def grid():
    yield "baseline", Rules()
    yield "old_trio", Rules(pm="all")
    yield "previous", Rules(ema="extended", target=3.5, extra=True)
    for target in (2.5, 3.5):
        for ema in ("morning", "trigger", "normal_pm", "extended"):
            for pm in (
                "off",
                "all",
                "normal",
                "quiet",
                "low",
                "late",
                "normal_swing",
                "quiet_swing",
                "late_swing",
            ):
                cfg = Rules(ema, pm, target, True)
                if cfg == Rules("extended", "off", 3.5, True):
                    continue
                yield f"{ema}-{pm}-{target}", cfg


def fit(sessions, signals, configs):
    early = [e for e in signals if e["at"][:10] < SPLIT]
    table = []
    for name, cfg in configs.items():
        events = plans(early, cfg)
        rows, _ = replay(events, sessions, cfg)
        summary = x.stats(rows)
        first = sum(r["net"] for r in rows if r["trading_day"] < MID)
        eligible = (
            116 <= len(rows) <= 161
            and summary["drawdown"] >= -11842.97
            and summary["net"] >= 37549.18
            and 0 < first < summary["net"]
        )
        table.append(
            dict(
                variant=name,
                **asdict(cfg),
                **summary,
                early=round(first, 2),
                later=round(summary["net"] - first, 2),
                eligible=eligible,
            )
        )
    save(OUT / "training.csv", table)
    picks = ["baseline", "old_trio", "previous"]
    for pm in (False, True):
        valid = [r for r in table if r["eligible"] and (r["pm"] != "off") == pm]
        ranked = sorted(
            valid,
            key=lambda r: min(r["early"], r["later"]) / abs(r["drawdown"]),
            reverse=True,
        )
        picks.extend(r["variant"] for r in ranked[:3])
    picks = list(dict.fromkeys(picks))
    (OUT / "selection.json").write_text(json.dumps(picks, indent=2))
    print("Early screen", picks, flush=True)
    return picks


def study(sessions, signals, configs):
    table = []
    for name, cfg in configs.items():
        rows, _ = replay(plans(signals, cfg), sessions, cfg)
        recent = x.stats([r for r in rows if r["trading_day"] >= SPLIT])
        summary = x.stats(rows)
        meets = (
            180 <= len(rows) <= 250
            and summary["net"] >= 55433.62
            and summary["drawdown"] >= -11842.97
        )
        table.append(
            dict(
                variant=name,
                **asdict(cfg),
                **summary,
                meets=meets,
                recent_net=recent["net"],
                recent_dd=recent["drawdown"],
                recent_n=recent["entries"],
            )
        )
        if meets or name in ("baseline", "old_trio"):
            print(
                name,
                len(rows),
                summary["net"],
                summary["drawdown"],
                recent["net"],
                recent["drawdown"],
                flush=True,
            )
    save(OUT / "exploratory.csv", table)
    return table


def check(sessions, signals, configs, labels, folder=OUT):
    scores, trades, decisions, components = [], [], [], []
    for name in labels:
        cfg = configs[name]
        events = plans(signals, cfg)
        for mode in x.MODES:
            subset = [
                e
                for e in events
                if mode != "complete_sessions"
                or not sessions[date.fromisoformat(e["at"][:10])][0].missing_minutes
            ]
            for phase in ("full", "restart"):
                book = (
                    subset
                    if phase == "full"
                    else [e for e in subset if e["at"][:10] >= SPLIT]
                )
                rows, log = replay(book, sessions, cfg, mode)
                desc = {"variant": name, "mode": mode, "phase": phase}
                scores.append(
                    dict(**desc, **x.stats(rows), **Counter(r["result"] for r in log))
                )
                if phase == "full":
                    recent = [r for r in rows if r["trading_day"] >= SPLIT]
                    scores.append(
                        dict(variant=name, mode=mode, phase="recent", **x.stats(recent))
                    )
                if mode == "profile":
                    trades.extend(dict(r, **desc) for r in rows)
                    decisions.extend(dict(r, **desc) for r in log)
                    for k in (EMA, MOM, PM):
                        for period, items in (
                            (("restart", rows),)
                            if phase == "restart"
                            else (("full", rows), ("recent", recent))
                        ):
                            components.append(
                                dict(
                                    variant=name,
                                    phase=period,
                                    strategy=k,
                                    **x.stats([r for r in items if r["strategy"] == k]),
                                )
                            )
        print("Checked", name, flush=True)
        for key, items in [
            ("results", scores),
            ("components", components),
            ("trades", trades),
            ("decisions", decisions),
        ]:
            save(folder / f"{key}.csv", items)


def main():
    logging.disable(logging.WARNING)
    OUT.mkdir(exist_ok=True)
    sessions, signals = x.read_data()
    signals = [
        e
        for e in signals
        if e["name"] in (EMA, MOM, PM) and (e["name"] != EMA or e["minutes"] == 15)
    ]
    configs = dict(grid())
    with x.engine(sessions):
        picks = fit(sessions, signals, configs)
        table = study(sessions, signals, configs)
        check(
            sessions,
            signals,
            configs,
            list(dict.fromkeys(picks + [r["variant"] for r in table if r["meets"]])),
        )


if __name__ == "__main__":
    main()
