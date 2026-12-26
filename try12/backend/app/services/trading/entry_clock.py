"""Carry the source minute through asynchronous signal dispatch and lock waits."""
from contextvars import ContextVar
from datetime import datetime, timedelta

source_minute: ContextVar[datetime | None] = ContextVar("source_minute", default=None)


def current(bar, now):
    return bar == now.replace(second=0, microsecond=0) - timedelta(minutes=1)


class ExpiredEntry(Exception):
    pass
