"""Follow-up study of hold duration and preference for lower premium among eligible contracts."""

import logging

from app.research.expansion80 import EMA, MODES, MOM, audit, engine, read_data


def candidates():
    configs = {"active": {}}
    for name, params in [
        ("regular", {}),
        ("lower1", {"cheaper": 1}),
        ("ema1", {"cheaper": 1, "scope": (EMA,)}),
        ("ema2", {"cheaper": 2, "scope": (EMA,)}),
        ("mom1", {"cheaper": 1, "scope": (MOM,)}),
    ]:
        for minutes in (60, 90, 120):
            configs[f"{name}_{minutes}"] = dict(
                extra=True, afternoon=True, stop=5, target=3.5, hold=minutes, **params
            )
    return configs


def main():
    logging.disable(logging.WARNING)
    sessions, signals = read_data()
    with engine(sessions):
        configs = candidates()
        audit(sessions, signals, configs, "duration", ("full", "retest"), MODES)


if __name__ == "__main__":
    main()
