"""Review eight_strategy output. All model choices are made on the early dates."""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
from collections import Counter, defaultdict
from datetime import date, time
from pathlib import Path
from types import SimpleNamespace

from app.core.trading_params import TradingParams
from app.research import data, metrics, options, sim, walkforward as wf
from app.research.eight_strategy import history
from app.services.trading import fills
from app.services.trading.option_selector import choose_expiry
from app.strategies.names import ORIGINAL_NAMES as NAMES

SPLIT = "2025-10-23"
MID = "2024-10-23"
EXITS = ("BASE", "A_FIXED_2R", "B_BE1R_2R")
FILTERS = {
    "ALL": lambda t: True,
    "PUT": lambda t: t["side"] == "SELL",
    "TREND": lambda t: t["f_move15"] > 0 and t["f_opening"] > 0,
    "CONFIRM": lambda t: t["f_body"] > 0,
    "RISK20": lambda t: t["risk_pts"] >= 20,
    "MORNING": lambda t: t["entry_time"] < "11:30",
}


def load(path):
    rows = []
    with path.open(encoding="utf8", newline="") as file:
        for row in csv.DictReader(file):
            for key in ("entry", "risk_pts", "plan_entry", "stop0", "r_gross", "hold_min",
                        "f_move15", "f_opening", "f_body", "mae_r", "mfe_r"):
                row[key] = float(row[key])
            row["entry_idx"] = int(row["entry_idx"])
            row["exit_idx"] = int(row["exit_idx"])
            rows.append(wf.apply_costs(row, wf.COST_MODELS["MEASURED"]))
    return sorted(rows, key=lambda r: (r["day"], r["entry_time"], NAMES.index(r["strategy"])))


def save(path, rows):
    with path.open("w", newline="", encoding="utf8") as file:
        writer = csv.DictWriter(file, fieldnames=list(dict.fromkeys(k for r in rows for k in r)))
        writer.writeheader()
        writer.writerows(rows)


def alternatives(rows, sessions):
    paths = {"BASE": rows}
    for variant in EXITS[1:]:
        paths[variant] = []
        for r in rows:
            session = sessions[r["day"]]
            trade = SimpleNamespace(**r, sign=1 if r["side"] == "BUY" else -1)
            outcome = sim.walk_exit(session, trade, variant, [])
            end = session.candles[outcome["exit_idx"]]["timestamp"]
            start = session.candles[trade.entry_idx]["timestamp"]
            row = dict(r, variant=variant, exit_time=end.strftime("%H:%M"), exit_idx=outcome["exit_idx"],
                       exit_px=outcome["exit_px"], exit_reason=outcome["reason"], r_gross=outcome["r"],
                       hold_min=(end-start).total_seconds()/60, ambiguous=outcome["ambiguous"],
                       mfe_r=None, mae_r=None)
            paths[variant].append(wf.apply_costs(row, wf.COST_MODELS["MEASURED"]))
    return paths


def portfolio(rows, cap=2):
    kept = []
    busy = {}
    counts = Counter()
    for r in rows:
        day = r["day"]
        if (cap and counts[day] >= cap) or r["entry_time"] <= busy.get(day, ""):
            continue
        kept.append(r)
        counts[day] += 1
        busy[day] = r["exit_time"]
    return kept


def cost_total(rows, key="HARSH"):
    return round(sum(wf.apply_costs(r, wf.COST_MODELS[key])["r_net"] for r in rows), 3)


def score(rows, boot=False):
    s = metrics.summarize(rows, boot=boot)
    monthly = Counter()
    for r in rows:
        monthly[r["day"][:7]] += r["r_net"]
    return {**s, "gross_r": cost_total(rows, "ZERO"), "stress_r": cost_total(rows),
            "months": len(monthly), "positive_months": sum(v > 0 for v in monthly.values())}


def choose(paths):
    """Rank on training data only. Expose weak winners, never auto-enable them."""
    table = []
    for variant, trades in paths.items():
        for name, rule in FILTERS.items():
            train = portfolio([r for r in trades if r["day"] < SPLIT and rule(r)], cap=None)
            s = score(train)
            halves = [sum(r["r_net"] for r in train if (r["day"] < MID) == early)
                      for early in (True, False)]
            qualified = (s["n"] >= 100 and s["sessions"] >= 60 and min(halves) > 0
                         and s["stress_r"] > 0 and (s["profit_factor"] or 0) >= 1.1)
            table.append(dict(entry=name, exit=variant, qualified=qualified,
                              year1=round(halves[0], 3), year2=round(halves[1], 3), **s))
    eligible = [s for s in table if s["n"] >= 100]
    best = max(eligible or table, key=lambda s: (s["qualified"], s.get("expectancy_r", -999)))
    return best, table


def compare(label, model, rows, train_pass=None):
    train = score([r for r in rows if r["day"] < SPLIT])
    test = score([r for r in rows if r["day"] >= SPLIT], boot=True)
    status, why = wf.classify_status(test, train.get("expectancy_r"), test["months"], test["positive_months"])
    return dict(strategy=label, model=model, training_pass=train_pass,
                train_n=train["n"], train_net=train.get("total_r", 0),
                train_stress=train["stress_r"], all_n=len(rows), all_net=cost_total(rows, "MEASURED"),
                all_stress=cost_total(rows), status="TRAIN_FAILED" if train_pass is False else status,
                holdout_status=status, holdout_reasons=" | ".join(why), **test)


async def snapshots():
    from sqlalchemy import text
    from app.db.base import AsyncSessionLocal, engine
    try:
        async with AsyncSessionLocal() as db:
            await db.execute(text("SET TRANSACTION READ ONLY"))
            return list(await db.execute(text("""
                SELECT snapshot_time, expiry, strike, option_type, bid, ask
                FROM option_chain_snapshots WHERE underlying='NIFTY' ORDER BY snapshot_time
            """)))
    finally:
        await engine.dispose()


def quote_store(root, local):
    quotes = {}
    for path in (root/"live_options.db", root/"options_archive.db", Path("backups/options_archive.db")):
        if path.exists():
            source = options.Quotes(str(path))
            for key in source.q:
                pair = source.quote(*key)
                if pair:
                    quotes[key] = pair
    if local:
        for ts, expiry, strike, opt, bid, ask in asyncio.run(snapshots()):
            dt = ts.astimezone(data.IST)
            if options.SESSION[0] <= dt.time() < options.SESSION[1] and bid and ask and 0 < bid <= ask:
                key = (dt.strftime("%Y-%m-%dT%H:%M"), str(expiry), float(strike), opt)
                quotes.setdefault(key, (float(bid), float(ask)))
    universe = defaultdict(set)
    for minute, expiry, _, _ in quotes:
        universe[minute].add(date.fromisoformat(expiry))
    return quotes, universe


def quote_replay(rows, store):
    quotes, universe = store
    params = TradingParams()
    result = []
    for r in rows:
        day = date.fromisoformat(r["day"])
        start, end = (r["day"]+"T"+r[k] for k in ("entry_time", "exit_time"))
        item = {k: r[k] for k in ("strategy", "day", "side", "entry_time", "exit_time", "variant")}
        result.append(item)
        if start not in universe:
            item["status"] = "NO_ENTRY_MINUTE"
            continue
        if start >= end:
            item["status"] = "UNSEQUENCED"
            continue
        decision = choose_expiry(list(universe[start]), today=day, now_t=time.fromisoformat(r["entry_time"]),
                                 underlying="NIFTY", tp=params)
        if not decision.expiry:
            item["status"] = "NO_EXPIRY"
            continue
        strike, opt = options.contract(r["plan_entry"], r["side"], 0)
        contract = (str(decision.expiry), strike, opt)
        item.update(expiry=contract[0], strike=strike, option=opt)
        entry, exit_pair = quotes.get((start, *contract)), quotes.get((end, *contract))
        if not entry or not exit_pair:
            item["status"] = "MISSING_ASK" if not entry else "MISSING_BID"
            continue
        slip = params.quote_slippage_pct/100
        buy = fills.ceil_tick(entry[1] * (1+slip))
        sell = fills.floor_tick(exit_pair[0] * (1-slip))
        qty = data.lot_size_on(day)
        charges = options.round_trip_charges(buy, sell, qty, params)
        item.update(status="MATCH", buy=buy, sell=sell, qty=qty, charges=charges,
                    net_inr=round((sell-buy)*qty-charges, 2))
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path("../../research"))
    parser.add_argument("--local", action="store_true")
    args = parser.parse_args()
    root, out = args.root, args.root/"eight"
    dataset = history(root/"nifty_history.db", args.local)
    sessions = {str(s.day): s for s in dataset.sessions}
    if json.loads((out/"fixed/coverage.json").read_text()) != dataset.quality:
        raise ValueError("History coverage changed. Regenerate the fixed and experimental runs first.")
    rows = load(out/"fixed/trades.csv")
    baseline = load(out/"trades.csv") if (out/"trades.csv").exists() else []
    params = TradingParams()
    flags = json.loads((root/"live_params.json").read_text())["user_strategy_flags"]
    allowed = [r for r in rows if flags.get(r["strategy"], True)
               and r["strategy"] not in params.evidence_blocked_strategies
               and (r["strategy"] not in params.pe_only_strategies or r["side"] == "SELL")]
    grid, report, candidates = [], [], []
    for name in NAMES:
        base = [r for r in rows if r["strategy"] == name]
        paths = alternatives(base, sessions)
        best, training = choose(paths)
        grid.extend(dict(strategy=name, **s) for s in training)
        picked = portfolio([r for r in paths[best["exit"]] if FILTERS[best["entry"]](r)], cap=None)
        if best["qualified"]:
            candidates.extend(picked)
        if baseline:
            report.append(compare(name, "ORIGINAL", [r for r in baseline if r["strategy"] == name]))
        report.append(compare(name, "FIXED", base))
        report.append(compare(name, best["entry"]+" / "+best["exit"], picked, best["qualified"]))
        print(name, best["entry"], best["exit"], best["qualified"], flush=True)
    candidates.sort(key=lambda r: (r["day"], r["entry_time"], NAMES.index(r["strategy"])))
    groups = {"ALL_EIGHT": portfolio(rows), "FLAGS": portfolio(allowed), "RESEARCH": portfolio(candidates)}
    experiments = {}
    if (out/"experiments/trades.csv").exists():
        if json.loads((out/"experiments/coverage.json").read_text()) != dataset.quality:
            raise ValueError("Regenerate the experimental run on the same history.")
        for r in load(out/"experiments/trades.csv"):
            experiments.setdefault(r["variant"], []).append(r)
        for label, trades in experiments.items():
            report.append(compare(trades[0]["strategy"], label, trades, train_pass=False))
        # Exploratory only. This pair was identified after examining the test period.
        pair = [r for k in ("Momentum2R", "MorningPullback") for r in experiments.get(k, [])]
        pair.sort(key=lambda r: (r["day"], r["entry_time"], NAMES.index(r["strategy"])))
        experiments["EXPLORATORY_PAIR"] = portfolio(pair)
        pair_score = compare("EXPLORATORY_PAIR", "POST_HOC", experiments["EXPLORATORY_PAIR"])
        report.append(dict(pair_score, status="EXPLORATORY"))
    if baseline:
        report.append(compare("ALL_EIGHT", "ORIGINAL", portfolio(baseline)))
    for label, trades in groups.items():
        report.append(compare(label, "PORTFOLIO", trades))
    save(out/"results.csv", report)
    save(out/"training.csv", grid)
    portfolios = {**groups, **experiments}
    save(out/"portfolio.csv", [dict(group=label, **r) for label, trades in portfolios.items() for r in trades])
    store = quote_store(root, args.local)
    matched = []
    for label, trades in {"INDIVIDUAL": rows, **portfolios}.items():
        replay = quote_replay(trades, store)
        matched.extend(dict(group=label, **r) for r in replay)
        print(label, Counter(r["status"] for r in replay), round(sum(r.get("net_inr", 0) for r in replay), 2))
    save(out/"quotes.csv", matched)
    print("sessions", len(sessions), "train", sum(day < SPLIT for day in sessions),
          "valid quote keys", len(store[0]), "days with quotes", len({t[:10] for t in store[1]}))


if __name__ == "__main__":
    main()
