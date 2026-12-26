"""Strict timestamp admission shared by the live cache, candles and raw replay."""
import math


def rejection(received, exchange_ms, price, previous=None, last_exchange=0):
    # Missing exchange time is supported for legacy rows. Never move the
    # exchange watermark backwards, including when such a row is admitted.
    if exchange_ms and exchange_ms > received.timestamp() * 1000:
        return "future"
    if price is None or not math.isfinite(price) or price <= 0:
        return "price"
    if previous is not None and received < previous:
        return "receipt_regression"
    if exchange_ms and exchange_ms < last_exchange:
        return "exchange_regression"
    return None
