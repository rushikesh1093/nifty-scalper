"""Independent clients, in-memory Redis double and disposable SQLite checkpoints."""
import asyncio
import importlib.util
import json
import multiprocessing as mp
import sqlite3
import time
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from redis.exceptions import WatchError

from app.services.broker import angel_client as ac
from app.services.broker import history_store as hs
from app.services.broker.history_store import Admission, HistoryStore, history_key


class Pipeline:
    """In-memory WATCH/MULTI/EXEC double. Shared bytes survive worker exit."""
    def __init__(self, shared, barrier=None, clock=time.time):
        self.shared, self.barrier, self.clock = shared, barrier, clock

    def pipeline(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def watch(self, key):
        self.before = self.shared.value
        if self.barrier is not None:
            barrier, self.barrier = self.barrier, None
            barrier.wait(timeout=10)

    async def get(self, key):
        return json.loads(self.shared.value or b"{}").get(key)

    async def time(self):
        now = self.clock()
        return int(now), int(now % 1 * 1e6)

    def multi(self):
        pass

    def set(self, key, value, nx=False):
        if nx:
            return self.enroll(key, value)
        self.after = json.dumps({**json.loads(self.before or b"{}"), key: value}).encode()

    async def enroll(self, key, value):
        data = json.loads(self.shared.value or b"{}")
        if key in data:
            return False
        self.shared.value = json.dumps({**data, key: value}).encode()
        return True

    async def execute(self):
        with self.shared.get_lock():
            if self.shared.value != self.before:
                raise WatchError()
            self.shared.value = self.after


def state(shared, code="DEMO"):
    return json.loads(json.loads(shared.value)[history_key(code)])


def mock_client(pipeline, status):
    budget = ac.HistoryBudget(store=HistoryStore(lambda: pipeline))
    client = ac.AngelClient()
    client.ensure_logged_in = AsyncMock()
    http = AsyncMock()
    client._client = AsyncMock(return_value=http)
    http.post.return_value = httpx.Response(
        status, request=httpx.Request("POST", "https://mock.invalid/"),
        headers={"Retry-After": "90"}, json={"status": True, "data": []})
    return budget, client, http


async def request(client, research=False):
    return await client.get_candle_data("NSE", "1", "ONE_MINUTE", "a", "b", research=research)


def worker(shared, barrier, status, code, research, result, checkpoint):
    hs.CHECKPOINT_DB = checkpoint
    budget, client, http = mock_client(Pipeline(shared, barrier), status)
    ac.settings.ANGEL_CLIENT_ID = ac._session.client_code = code
    ac.history_budget = budget
    try:
        asyncio.run(request(client, research))
        outcome = "ok"
    except ac.HistoryDeferred as exc:
        outcome = str(exc)
    result.send((http.post.await_count, outcome))
    result.close()


ctx = mp.get_context("spawn")


@pytest.fixture
def enrolled(tmp_path, monkeypatch):
    monkeypatch.setattr(hs, "CHECKPOINT_DB", tmp_path / "checkpoint.sqlite3")
    shared = ctx.Array("c", 100000)
    store = HistoryStore(lambda: Pipeline(shared))
    for code in ("demo", "second"):
        asyncio.run(store.enroll(history_key(code), verified_idle=True))
    return shared


def run_workers(shared, *jobs):
    barrier = ctx.Barrier(len(jobs)) if len(jobs) > 1 else None
    started = []
    try:
        for job in jobs:
            reader, writer = ctx.Pipe(duplex=False)
            process = ctx.Process(target=worker, args=(shared, barrier, *job, writer, hs.CHECKPOINT_DB))
            process.start()
            writer.close()
            started.append((process, reader))
        for process, _ in started:
            process.join(20)
            assert process.exitcode == 0
        return [reader.recv() for _, reader in started]
    finally:
        for process, reader in started:
            if process.is_alive():
                process.terminate()
                process.join(5)
            reader.close()
            process.close()


def test_racing_processes_share_throttle_and_restart(enrolled):
    shared = enrolled
    results = run_workers(shared, (429, "demo", False), (429, " DEMO ", True))
    assert sorted(n for n, _ in results) == [0, 1]
    assert all("History" in reason for _, reason in results)
    s = state(shared)
    assert len(s["all"]) == 1 and s["until"] - s["all"][0] >= 90
    assert run_workers(shared, (200, "DEMO", False))[0][0] == 0
    assert run_workers(shared, (200, "second", False)) == [(1, "ok")]


def test_racing_successes_are_spaced(enrolled):
    shared = enrolled
    assert run_workers(shared, (200, "demo", False), (200, "demo", False)) == [(1, "ok")] * 2
    a, b = state(shared)["all"]
    assert b - a >= 1


@pytest.fixture
def setup_history(monkeypatch, enrolled):
    shared = enrolled
    pipe = Pipeline(shared, clock=lambda: 5000.)
    budget, client, http = mock_client(pipe, 200)
    monkeypatch.setattr(ac.settings, "ANGEL_CLIENT_ID", "demo")
    monkeypatch.setattr(ac._session, "client_code", "demo")
    monkeypatch.setattr(ac, "history_budget", budget)
    return budget, client, http, shared, pipe


async def test_failure_closed_and_identity_guard(setup_history):
    budget, client, http, shared, pipe = setup_history
    pipe.time = AsyncMock(side_effect=ConnectionError)
    with pytest.raises(ac.HistoryDeferred, match="unavailable"):
        await request(client)
    client.ensure_logged_in.assert_not_awaited()
    del pipe.time
    ac._session.client_code = "other"
    with pytest.raises(ac.HistoryDeferred, match="identity"):
        await request(client)
    http.post.assert_not_awaited()


@pytest.mark.parametrize("loss", ["empty", "stale", "deleted", "corrupt"])
async def test_restart_rejects_unverified_state(setup_history, loss):
    budget, client, http, shared, pipe = setup_history
    key = history_key("demo")
    before = shared.value
    http.post.return_value = httpx.Response(429)
    with pytest.raises(ac.HistoryDeferred, match="throttled"):
        await request(client)
    latest = shared.value
    records = json.loads(latest)
    records.pop(key)
    if loss == "corrupt":
        records[key] = "{}"
    shared.value = {"empty": b"{}", "stale": before}.get(loss, json.dumps(records).encode())
    damaged = shared.value
    for action in (request(client), budget.store.pause(key, True),
                   budget.store.finish(key, "old"), budget.store.enroll(key, verified_idle=True)):
        with pytest.raises(hs.HistoryRecoveryRequired):
            await action
    assert shared.value == damaged
    assert client.ensure_logged_in.await_count == http.post.await_count == 1
    shared.value = latest
    with pytest.raises(ac.HistoryDeferred, match="budget unavailable"):
        await request(client)
    assert http.post.await_count == 1


def test_stale_checkpoint_blocks_fresh_processes(enrolled):
    old = enrolled.value
    assert run_workers(enrolled, (429, "demo", False))[0][0] == 1
    enrolled.value = old
    results = run_workers(enrolled, (200, "demo", True), (200, "demo", False))
    assert all(n == 0 and "stale" in why for n, why in results)
    assert enrolled.value == old
    assert run_workers(enrolled, (200, "second", False)) == [(1, "ok")]


async def test_missing_checkpoint_is_not_created(setup_history, monkeypatch, tmp_path):
    budget, client, http, shared, pipe = setup_history
    monkeypatch.setattr(hs, "CHECKPOINT_DB", tmp_path / "absent.sqlite3")
    with pytest.raises(hs.HistoryRecoveryRequired):
        await request(client)
    assert not hs.CHECKPOINT_DB.exists()
    client.ensure_logged_in.assert_not_awaited()
    http.post.assert_not_awaited()


async def test_lost_reservation_commit_blocks_new_admission(setup_history):
    budget, client, http, shared, pipe = setup_history
    pipe.execute = AsyncMock(side_effect=ConnectionError)
    with pytest.raises(ac.HistoryDeferred, match="unavailable"):
        await request(client)
    del pipe.execute
    with pytest.raises(hs.HistoryRecoveryRequired):
        await request(client)
    client.ensure_logged_in.assert_not_awaited()
    http.post.assert_not_awaited()


async def test_loss_during_login_blocks_http(setup_history):
    budget, client, http, shared, pipe = setup_history
    async def lose():
        shared.value = b"{}"
    client.ensure_logged_in.side_effect = lose
    with pytest.raises(hs.HistoryRecoveryRequired):
        await request(client)
    http.post.assert_not_awaited()
    assert shared.value == b"{}"


async def test_timeout_is_charged_and_retry_counts(setup_history):
    budget, client, http, shared, pipe = setup_history
    http.post.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        await request(client)
    pipe.clock = lambda: 5001.
    http.post.side_effect = None
    await request(client)
    assert state(shared)["all"] == [5000., 5001.]


async def test_feed_pause_blocks_another_process(setup_history):
    budget, client, http, shared, pipe = setup_history
    pipe.clock = time.time
    budget.paused = True
    await budget.publisher_task
    n, reason = run_workers(shared, (200, "demo", True))[0]
    assert n == 0 and "interrupted" in reason
    assert run_workers(shared, (200, "demo", False)) == [(1, "ok")]
    budget.paused = False
    await budget.publisher_task
    assert not state(shared)["feeds"]


async def test_research_deferral_is_resumable(setup_history, monkeypatch, tmp_path):
    import redis.asyncio
    budget, client, http, shared, pipe = setup_history
    path = Path(__file__).resolve().parents[3] / "research" / "backfill_history.py"
    spec = importlib.util.spec_from_file_location("backfill_history", path)
    mod = importlib.util.module_from_spec(spec)
    import sys
    monkeypatch.setattr(sys, "path", sys.path.copy())
    spec.loader.exec_module(mod)
    mod.futures_tokens = AsyncMock(return_value=[])
    mod.DB = tmp_path / "research.db"
    monkeypatch.setattr(redis.asyncio, "from_url", lambda *a, **kw: pipe)
    monkeypatch.setattr(ac.AngelClient, "ensure_logged_in", AsyncMock())
    monkeypatch.setattr(ac.AngelClient, "_client", AsyncMock(return_value=http))
    http.post.return_value = httpx.Response(429)
    day = date(2026, 12, 24)
    with pytest.raises(ac.HistoryDeferred):
        await mod.main(day, day)
    assert http.post.await_count == 1 and state(shared)["low"] == [5000.]
    with pytest.raises(ac.HistoryDeferred):
        await request(client)
    client.ensure_logged_in.assert_not_awaited()
    db = sqlite3.connect(mod.DB)
    try:
        assert db.execute("select count(*) from chunks").fetchone() == (0,)
        http.post.return_value = httpx.Response(
            200, request=httpx.Request("POST", "https://mock.invalid/"),
            json={"status": True, "data": []})
        times = iter([5065.] * 3 + [5075.] * 3)
        pipe.clock = lambda: next(times)
        await mod.main(day, day)
        assert db.execute("select count(*) from chunks").fetchone() == (2,)
        assert state(shared)["low"] == [5000., 5065., 5075.]
    finally:
        db.close()


async def test_shared_backoff_uses_redis_time(setup_history):
    budget, client, http, shared, pipe = setup_history
    http.post.return_value = httpx.Response(429, headers={"Retry-After": "Thu, 01 Jan 1970 01:25:00 GMT"})
    with pytest.raises(ac.HistoryDeferred):
        await request(client)
    assert state(shared)["until"] == 5100.
    pipe.clock = lambda: 5100.
    second = ac.AngelClient(history_redis=pipe)
    second._client = client._client
    second.ensure_logged_in = client.ensure_logged_in
    with pytest.raises(ac.HistoryDeferred):
        await request(second)
    assert state(shared)["until"] == 5225.


async def test_lost_throttle_requires_recovery_after_lease_expiry(setup_history):
    budget, client, http, shared, pipe = setup_history
    async def lose_redis(*args, **kwargs):
        pipe.time = AsyncMock(side_effect=ConnectionError)
        return httpx.Response(429, headers={"Retry-After": "600"})
    http.post.side_effect = lose_redis
    with pytest.raises(ac.HistoryDeferred, match="unavailable"):
        await request(client)
    del pipe.time
    key = history_key("demo")
    pipe.clock = lambda: 5245.
    assert (await budget.store.reserve(key, False, "new"))[0] > 0
    pipe.clock = lambda: 5276.
    with pytest.raises(hs.HistoryRecoveryRequired, match="outcome"):
        await request(client)
    assert http.post.await_count == 1
    assert state(shared)["all"] == [5000.]
    pipe.clock = lambda: 9000.
    await budget.store.finish(key, state(shared)["owner"], delay=600.)
    with pytest.raises(ac.HistoryDeferred, match="budget unavailable"):
        await request(client)
    assert state(shared)["until"] == 9600.
    assert http.post.await_count == 1


async def test_undispatched_lease_can_expire(setup_history):
    budget, _, _, shared, pipe = setup_history
    key = history_key("demo")
    assert (await budget.store.reserve(key, False, "first"))[0] == 0
    pipe.clock = lambda: 5276.
    assert (await budget.store.reserve(key, False, "new"))[0] == 0
    assert state(shared)["all"] == [5000., 5276.]


async def test_waiting_priority_precedes_research(setup_history):
    budget, client, http, shared, pipe = setup_history
    await request(client)
    key = history_key("demo")
    assert (await budget.store.reserve(key, False, "urgent"))[0] == 1
    pipe.clock = lambda: 5001.
    assert (await budget.store.reserve(key, True, "low"))[0] > 0
    assert (await budget.store.reserve(key, False, "urgent"))[0] == 0


@pytest.mark.parametrize("blocker", ["none", "busy", "urgent", "cooldown", "minute", "hour"])
async def test_spacing_must_be_the_only_blocker(setup_history, blocker):
    budget, _, _, _, _ = setup_history
    key = history_key("demo")

    def seed(s, now):
        s["low"] = [now - 9.8]
        s["all"] = s["low"].copy()
        if blocker in ("busy", "urgent", "cooldown"):
            s["until" if blocker == "cooldown" else blocker] = now + .05
        if blocker == "minute":
            s["all"] = [now - 59.9 + i for i in range(44)] + s["low"]
        if blocker == "hour":
            s["all"] = [now - 3599.9 + i for i in range(2399)] + s["low"]

    await budget.store.update(key, seed)
    admission = await budget.store.reserve(key, True, "worker")
    assert admission.wait > 0
    assert admission.spacing_only == (blocker == "none")


@pytest.mark.parametrize("case,retries", [
    ("success", 1), ("chart", 0), ("too_long", 0), ("exhausted", 2),
    ("paused", 1), ("coordinator", 1), ("cooldown", 1), ("quota", 1),
])
async def test_bounded_spacing_rechecks(setup_history, monkeypatch, case, retries):
    budget, client, http, _, _ = setup_history
    elapsed = []
    budget.clock = lambda: sum(elapsed)

    async def sleep(seconds):
        elapsed.append(seconds)

    monkeypatch.setattr(ac.asyncio, "sleep", sleep)

    def admission(wait, spacing=True, cooldown=0.):
        return Admission(wait, cooldown, 0, 1, 1, spacing)

    results = [admission(10, False), admission(1.1 if case == "too_long" else .08)]
    results.extend({
        "success": [admission(0, False)],
        "exhausted": [admission(.04), admission(.03)],
        "paused": [ac.HistoryDeferred("Market delivery interrupted")],
        "coordinator": [ac.HistoryDeferred("History coordinator unavailable")],
        "cooldown": [admission(.02, False, .02)],
        "quota": [admission(.01, False)],
    }.get(case, []))
    budget.store.reserve = AsyncMock(side_effect=results)
    budget.store.confirm = AsyncMock()
    budget.store.finish = AsyncMock()
    if case == "success":
        await request(client, research=True)
        http.post.assert_awaited_once()
        assert elapsed == [10, .08]
    else:
        with pytest.raises(ac.HistoryDeferred):
            await client.get_candle_data("NSE", "1", "ONE_MINUTE", "a", "b",
                                         research=case != "chart", option_chart=case == "chart")
        client.ensure_logged_in.assert_not_awaited()
        http.post.assert_not_awaited()
    assert budget.counts["research_spacing_retries"] == retries
    assert budget.store.reserve.await_count == 2 + retries
    assert sum(elapsed) <= 11


@pytest.mark.parametrize("low,n,spacing,expected", [
    (False, 45, 1, 15), (False, 2400, 1, 1200),
    (True, 6, 10, 0), (True, 360, 10, 0), (True, 1, 1, 9),
])
async def test_rolling_windows(setup_history, low, n, spacing, expected):
    budget, _, _, shared, _ = setup_history
    key = history_key("demo")
    def seed(s, now):
        s["all"] = [now - i * spacing for i in range(n, 0, -1)]
        if low:
            s["low"] = list(s["all"])
    await budget.store.update(key, seed)
    assert (await budget.store.reserve(key, low, "owner"))[0] == expected
