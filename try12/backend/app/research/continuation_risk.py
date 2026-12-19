"""Keep Momentum and all global limits unchanged. Limit afternoon risk independently."""

import logging
from dataclasses import asdict

from app.research.continuation80 import (
    EMA,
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
from app.research.continuation_exit import inputs

FOLDER = OUT / "risk"


def variants():
    for pm in ("all", "low", "normal", "quiet", "stagger"):
        for limit in (1200, 1600):
            for first in (False, True):
                for premium in (0.15, 0.20):
                    if premium == 0.20 and not first:
                        continue
                    name = f"split-{pm}-{limit}-sl{premium}-first{first}"
                    yield (
                        name,
                        Rules(
                            "split",
                            pm,
                            extra=True,
                            pm_limit=limit,
                            ema_only_ranking=True,
                            pm_stop=premium,
                            first_only=first,
                        ),
                    )
    for ema in ("morning", "split", "normal_pm"):
        for pm in ("quiet", "normal", "low", "all", "stagger", "break"):
            for limit in (1200, 1400, 1600):
                for ranking in ("standard", "ema", "both"):
                    name = f"{ema}-{pm}-{limit}-{ranking}"
                    yield (
                        name,
                        Rules(
                            ema,
                            pm,
                            extra=ranking != "standard",
                            pm_limit=limit,
                            ema_only_ranking=True,
                            cheaper_pm=ranking == "both",
                        ),
                    )
    for pm in ("all", "quiet"):
        for trend in ("down_day", "falling", "below_opening", "clean_break"):
            for limit in (1200, 1600):
                for ranking in ("ema", "standard"):
                    yield (
                        f"split-{pm}-{trend}-{limit}-{ranking}",
                        Rules(
                            "split",
                            pm,
                            extra=ranking == "ema",
                            pm_limit=limit,
                            ema_only_ranking=True,
                            pm_filter=trend,
                        ),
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
            info = x.stats(rows)
            recent = x.stats([r for r in rows if r["trading_day"] >= SPLIT])
            passed = (
                180 <= len(rows) <= 250
                and info["net"] >= 55433.62
                and info["drawdown"] >= -11842.97
            )
            parts = {}
            for k, n in (("pm", PM), ("ema", EMA)):
                data = x.stats([r for r in rows if r["strategy"] == n])
                parts.update(
                    {k + "_" + a: data[a] for a in ("entries", "net", "ex_best_day")}
                )
            table.append(
                dict(
                    variant=label,
                    **asdict(cfg),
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
        labels = [r["variant"] for r in table if r["passes"]]
        check(s, e, configs, labels, FOLDER)


if __name__ == "__main__":
    main()
