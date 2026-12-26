"""Eligibility shared by the paper trial and its modeled comparator."""
RETRY = {"MOMENTUM_BURST", "AFTERNOON_CONTINUATION"}


def retry_eligible(*, underlying, strategy, original_stop, stage, code, clamp, data_ok, vol):
    return (
        underlying == "NIFTY"
        and strategy in RETRY
        and original_stop == 0.20
        and stage == "SIZING"
        and code == "SIZED_TO_ZERO"
        and clamp == "max_risk_per_trade"
        and data_ok
        and vol == "NORMAL"
    )
