"""Second, exploratory study of EMA stop placement and failed afternoon breaks."""

import logging
from datetime import date

from app.research.continuation80 import (
    EMA,
    MOM,
    OUT,
    PM,
    SPLIT,
    Rules,
    check,
    plans,
    replay,
    save,
    x,
)
from app.research.expansion_verify import stats

FOLDER = OUT / "followup"


def inputs():
    sessions, signals = x.read_data()
    eligible = []
    for e in signals:
        if e["name"] == PM:
            bars = sessions[date.fromisoformat(e["at"][:10])][0].candles
            i = e["idx"]
            # The preceding six completed bars exclude the five-minute breakout itself.
            e["floor"] = min(b["low"] for b in bars[i - 35 : i - 5])
            e["morning_low"] = min(b["low"] for b in bars[:135])
            e["down_day"] = e["spot"] < bars[0]["open"]
            e["falling"] = e["spot"] < bars[i - 60]["open"]
            e["below_opening"] = e["spot"] < min(b["low"] for b in bars[:15])
            e["clean_break"] = e["spot"] < (e["floor"] - 2)
            assert e["spot"] < e["floor"]
        if e["name"] in (MOM, PM) or (e["name"] == EMA and e["minutes"] == 15):
            eligible.append(e)
    return sessions, eligible


def variants():
    for ema in ("morning", "split", "structural", "normal", "normal_pm"):
        for pm in ("low", "normal", "quiet", "all"):
            for reclaim in (True, False):
                for target in (2.5, 3.5):
                    yield (
                        f"{ema}-{pm}-{'exit' if reclaim else 'hold'}-{target}",
                        Rules(ema, pm, target, True, reclaim),
                    )


def main():
    logging.disable(logging.WARNING)
    FOLDER.mkdir(exist_ok=True, parents=True)
    s, e = inputs()
    configs = dict(variants())
    table = []
    with x.engine(s):
        for label, cfg in configs.items():
            rows, _ = replay(plans(e, cfg), s, cfg)
            info = stats(rows)
            recent = stats([r for r in rows if r["trading_day"] >= SPLIT])
            parts = {}
            for name, key in ((EMA, "ema"), (MOM, "mom"), (PM, "pm")):
                data = stats([r for r in rows if r["strategy"] == name])
                parts.update(
                    {key + "_" + a: data[a] for a in ("entries", "net", "ex_best_day")}
                )
            passed = (
                180 <= len(rows) <= 250
                and info["net"] >= 55433.62
                and info["drawdown"] >= -11842.97
            )
            table.append(
                dict(
                    variant=label,
                    **info,
                    **parts,
                    passes=passed,
                    recent_net=recent["net"],
                    recent_dd=recent["drawdown"],
                )
            )
            if passed:
                print(
                    label,
                    len(rows),
                    info["net"],
                    info["drawdown"],
                    recent["net"],
                    recent["drawdown"],
                    flush=True,
                )
        save(FOLDER / "screen.csv", table)
        candidates = [
            r
            for r in table
            if r["passes"] and r["ema_net"] >= 28036.91 and r["pm_ex_best_day"] > 0
        ]
        labels = [r["variant"] for r in candidates]
        if not labels:
            labels = [r["variant"] for r in table if r["passes"]]
        print("Checking", labels, flush=True)
        check(s, e, configs, labels, FOLDER)


if __name__ == "__main__":
    main()
