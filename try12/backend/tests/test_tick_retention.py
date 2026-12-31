"""
Tick retention: ticks older than the retention window are backed up to a
verified .csv.gz and only then deleted; recent ticks are untouched; a day whose
backup fails is kept; and a LOW DISK warning is logged below the threshold.
"""
import csv
import gzip
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.db.models.tick import Tick
from app.services.market_data import tick_retention as tr
from tests.helpers import run

TODAY = date(2026, 10, 23)


@pytest.fixture(autouse=True)
def _ticks_table(sqlite_db):
    from app.db.base import Base

    async def _go():
        async with sqlite_db() as db:
            conn = await db.connection()
            await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=[Tick.__table__]))
            await db.commit()
    run(_go())


def _add_ticks(Session, day: date, n: int, token="T1"):
    """n ticks at 10:00 IST on *day* (04:30 UTC), one second apart."""
    base = datetime(day.year, day.month, day.day, 4, 30, tzinfo=timezone.utc)

    async def _go():
        async with Session() as db:
            for i in range(n):
                db.add(Tick(token=token, symbol="S", exchange="NFO", ltp=100.0 + i,
                            best_bid=99.0, best_ask=101.0, volume=i, oi=10,
                            timestamp=base + timedelta(seconds=i)))
            await db.commit()
    run(_go())


def _count(Session, day=None):
    async def _go():
        async with Session() as db:
            q = select(func.count()).select_from(Tick)
            if day is not None:
                lo, hi = tr._day_bounds(day)
                q = q.where(Tick.timestamp >= lo, Tick.timestamp < hi)
            return (await db.execute(q)).scalar_one()
    return run(_go())


def test_old_days_are_backed_up_then_deleted_and_recent_days_kept(sqlite_db, tmp_path):
    old1, old2, recent = TODAY - timedelta(days=40), TODAY - timedelta(days=31), TODAY - timedelta(days=5)
    _add_ticks(sqlite_db, old1, 7)
    _add_ticks(sqlite_db, old2, 5)
    _add_ticks(sqlite_db, recent, 4)
    res = run(tr.run_cleanup(sqlite_db, retention_days=30, backup_dir=tmp_path, today=TODAY))
    assert [(d, n) for d, n, _ in res.days_backed_up] == [(old1, 7), (old2, 5)]
    assert res.rows_deleted == 12 and not res.days_failed
    assert _count(sqlite_db) == 4 and _count(sqlite_db, recent) == 4
    # the backup holds every column of every deleted row
    with gzip.open(tmp_path / f"ticks_{old1.isoformat()}.csv.gz", "rt", newline="") as fh:
        rows = list(csv.reader(fh))
    assert rows[0] == tr.COLUMNS and len(rows) == 1 + 7
    assert [float(r[rows[0].index("ltp")]) for r in rows[1:]] == [100.0 + i for i in range(7)]


def test_the_cutoff_day_itself_is_kept(sqlite_db, tmp_path):
    edge = TODAY - timedelta(days=30)
    _add_ticks(sqlite_db, edge, 3)
    res = run(tr.run_cleanup(sqlite_db, retention_days=30, backup_dir=tmp_path, today=TODAY))
    assert res.rows_deleted == 0 and _count(sqlite_db) == 3


def test_a_failed_backup_deletes_nothing(sqlite_db, tmp_path, monkeypatch):
    old = TODAY - timedelta(days=45)
    _add_ticks(sqlite_db, old, 6)

    def _boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(tr.gzip, "open", _boom)
    res = run(tr.run_cleanup(sqlite_db, retention_days=30, backup_dir=tmp_path, today=TODAY))
    assert res.rows_deleted == 0 and res.days_failed and "disk full" in res.days_failed[0][1]
    assert _count(sqlite_db) == 6                                   # still there


def test_a_backup_that_does_not_match_the_db_deletes_nothing(sqlite_db, tmp_path, monkeypatch):
    old = TODAY - timedelta(days=45)
    _add_ticks(sqlite_db, old, 6)
    real_reader = tr.csv.reader

    def _short(fh):                                                  # a truncated file
        rows = list(real_reader(fh))
        return iter(rows[:-1])
    monkeypatch.setattr(tr.csv, "reader", _short)
    res = run(tr.run_cleanup(sqlite_db, retention_days=30, backup_dir=tmp_path, today=TODAY))
    assert res.rows_deleted == 0 and "backup check failed" in res.days_failed[0][1]
    assert _count(sqlite_db) == 6
    assert not list(tmp_path.glob("*.csv.gz"))                       # no half backup left


def test_running_again_is_a_no_op(sqlite_db, tmp_path):
    _add_ticks(sqlite_db, TODAY - timedelta(days=40), 3)
    run(tr.run_cleanup(sqlite_db, retention_days=30, backup_dir=tmp_path, today=TODAY))
    again = run(tr.run_cleanup(sqlite_db, retention_days=30, backup_dir=tmp_path, today=TODAY))
    assert again.rows_deleted == 0 and not again.days_backed_up


def test_low_disk_is_logged(sqlite_db, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(tr, "free_disk_gb", lambda p: 1.4)
    run(tr.run_cleanup(sqlite_db, retention_days=30, backup_dir=tmp_path, today=TODAY,
                       low_disk_warn_gb=2.0))
    assert "LOW DISK" in caplog.text


def test_the_job_is_started_and_stopped_with_the_app():
    import inspect
    import app.main as main
    src = inspect.getsource(main.lifespan)
    assert "tick_retention.start()" in src and "tick_retention.stop()" in src


# ── quarantine (audit D8) ────────────────────────────────────────────────────

def test_quarantine_moves_only_the_named_days(sqlite_db, tmp_path):
    bad1, bad2, good = date(2026, 10, 5), date(2026, 10, 6), date(2026, 10, 12)
    _add_ticks(sqlite_db, bad1, 6)
    _add_ticks(sqlite_db, bad2, 3)
    _add_ticks(sqlite_db, good, 4)
    out = tmp_path / "quarantine"
    done = run(tr.quarantine_days(sqlite_db, [bad2, bad1, date(2026, 10, 7)], out,
                                  "stamped 5h30m early"))
    assert [(d, n) for d, n, _ in done] == [(bad1, 6), (bad2, 3)]   # the empty day is skipped
    assert _count(sqlite_db) == 4 and _count(sqlite_db, good) == 4
    with gzip.open(out / "ticks_2026-10-05.csv.gz", "rt", newline="") as fh:
        rows = list(csv.reader(fh))
    assert rows[0] == tr.COLUMNS and len(rows) == 1 + 6
    log = (out / "QUARANTINE.txt").read_text(encoding="utf-8")
    assert "2026-10-05" in log and "stamped 5h30m early" in log
    assert not (out / "ticks_2026-10-07.csv.gz").exists()


def test_quarantine_keeps_a_day_whose_backup_fails(sqlite_db, tmp_path, monkeypatch):
    _add_ticks(sqlite_db, date(2026, 10, 5), 5)

    async def _boom(db, day, out_dir):
        raise RuntimeError("disk full")
    monkeypatch.setattr(tr, "_backup_day", _boom)
    with pytest.raises(RuntimeError):
        run(tr.quarantine_days(sqlite_db, [date(2026, 10, 5)], tmp_path, "bad"))
    assert _count(sqlite_db) == 5


def _archived(path):
    with gzip.open(path, "rt", newline="", encoding="utf-8") as f:
        return [(int(r["id"]), r["token"], float(r["ltp"])) for r in csv.DictReader(f)]


def _interrupt_cleanup(factory, folder, monkeypatch, *, batch=1):
    """Raise after a real committed delete, leaving a partially drained day."""
    from sqlalchemy.ext.asyncio import AsyncSession

    commit = AsyncSession.commit
    commits = 0

    async def interrupt(session):
        nonlocal commits
        await commit(session)
        commits += 1
        if commits == batch:
            raise InterruptedError("power loss after commit")

    with monkeypatch.context() as patch:
        patch.setattr(tr, "BATCH", 2)
        patch.setattr(AsyncSession, "commit", interrupt)
        result = run(tr.run_cleanup(factory, retention_days=30, backup_dir=folder, today=TODAY))
    assert result.days_failed and "power loss" in result.days_failed[0][1]


@pytest.mark.parametrize("batch", [1, 2])
def test_retry_keeps_every_tick_after_partial_delete(sqlite_db, tmp_path, monkeypatch, batch):
    day = TODAY - timedelta(days=31)
    _add_ticks(sqlite_db, day, 5)
    _add_ticks(sqlite_db, TODAY, 1)
    _interrupt_cleanup(sqlite_db, tmp_path, monkeypatch, batch=batch)
    path = tmp_path / f"ticks_{day}.csv.gz"
    original = path.read_bytes()
    assert _count(sqlite_db, day) == 5 - 2 * batch
    result = run(tr.run_cleanup(sqlite_db, retention_days=30, backup_dir=tmp_path, today=TODAY))
    assert not result.days_failed and result.rows_deleted == 5 - 2 * batch
    assert _archived(path) == [(1, "T1", 100), (2, "T1", 101), (3, "T1", 102),
                               (4, "T1", 103), (5, "T1", 104)]
    assert path.read_bytes() == original
    assert _count(sqlite_db) == _count(sqlite_db, TODAY) == 1


def test_retry_preserves_late_ticks_and_prior_archive(sqlite_db, tmp_path, monkeypatch):
    day = TODAY - timedelta(days=31)
    _add_ticks(sqlite_db, day, 3)
    _interrupt_cleanup(sqlite_db, tmp_path, monkeypatch)
    _add_ticks(sqlite_db, day, 1, token="late")
    result = run(tr.run_cleanup(sqlite_db, retention_days=30, backup_dir=tmp_path, today=TODAY))
    assert not result.days_failed and result.rows_deleted == 2
    assert _archived(tmp_path / f"ticks_{day}.csv.gz") == [
        (1, "T1", 100), (2, "T1", 101), (3, "T1", 102), (4, "late", 100)]
    assert _count(sqlite_db) == 0


@pytest.mark.parametrize("damage", ["truncated", "conflicting"])
def test_retry_refuses_damaged_backup(sqlite_db, tmp_path, monkeypatch, damage):
    day = TODAY - timedelta(days=31)
    _add_ticks(sqlite_db, day, 3)
    _interrupt_cleanup(sqlite_db, tmp_path, monkeypatch)
    path = tmp_path / f"ticks_{day}.csv.gz"
    if damage == "truncated":
        path.write_bytes(path.read_bytes()[:-6])
    else:
        path.write_bytes(gzip.compress(gzip.decompress(path.read_bytes()).replace(b"102.0", b"999.0")))
    prior = path.read_bytes()
    result = run(tr.run_cleanup(sqlite_db, retention_days=30, backup_dir=tmp_path, today=TODAY))
    assert result.days_failed and result.rows_deleted == 0
    assert path.read_bytes() == prior
    assert _count(sqlite_db) == 1


def test_repeat_quarantine_cannot_erase_the_only_copy(sqlite_db, tmp_path):
    day = TODAY - timedelta(days=31)
    _add_ticks(sqlite_db, day, 2)
    run(tr.quarantine_days(sqlite_db, [day], tmp_path, "bad date"))
    assert run(tr.quarantine_days(sqlite_db, [day], tmp_path, "retry")) == []
    assert _archived(tmp_path / f"ticks_{day}.csv.gz") == [(1, "T1", 100), (2, "T1", 101)]


def test_late_commit_below_max_id_survives_until_backed_up(sqlite_db, tmp_path, monkeypatch):
    day = TODAY - timedelta(days=31)
    _add_ticks(sqlite_db, day, 1)
    original = tr._backup_day

    async def add(tick_id):
        async with sqlite_db() as db:
            db.add(Tick(id=tick_id, token="new", symbol="S", exchange="NFO", ltp=200.0,
                        timestamp=datetime.combine(day, datetime.min.time()) + timedelta(hours=5)))
            await db.commit()

    run(add(3))

    async def interleaved(db, day, folder):
        result = await original(db, day, folder)
        # A concurrent transaction can commit an earlier sequence number late.
        await db.rollback()  # release the SQLite read snapshot
        await add(2)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(tr, "_backup_day", interleaved)
        first = run(tr.run_cleanup(sqlite_db, retention_days=30, backup_dir=tmp_path, today=TODAY))
    assert not first.days_failed and first.rows_deleted == 2
    assert _count(sqlite_db) == 1
    again = run(tr.run_cleanup(sqlite_db, retention_days=30, backup_dir=tmp_path, today=TODAY))
    assert not again.days_failed and again.rows_deleted == 1
    assert _archived(tmp_path / f"ticks_{day}.csv.gz") == [
        (1, "T1", 100), (2, "new", 200), (3, "new", 200)]


def test_directory_sync_failure_blocks_first_delete_and_retry(sqlite_db, tmp_path, monkeypatch):
    day = TODAY - timedelta(days=31)
    _add_ticks(sqlite_db, day, 3)

    def fail_sync(folder):
        raise OSError("sync failed")

    with monkeypatch.context() as patch:
        patch.setattr(tr, "_sync_directory", fail_sync, raising=False)
        for _ in range(2):
            result = run(tr.run_cleanup(sqlite_db, retention_days=30, backup_dir=tmp_path, today=TODAY))
            assert result.days_failed and "sync failed" in result.days_failed[0][1]
            assert _count(sqlite_db) == 3
            assert len(_archived(tmp_path / f"ticks_{day}.csv.gz")) == 3
    result = run(tr.run_cleanup(sqlite_db, retention_days=30, backup_dir=tmp_path, today=TODAY))
    assert not result.days_failed and result.rows_deleted == 3


def test_unreadable_archive_is_never_treated_as_missing(sqlite_db, tmp_path, monkeypatch):
    day = TODAY - timedelta(days=31)
    _add_ticks(sqlite_db, day, 3)
    _interrupt_cleanup(sqlite_db, tmp_path, monkeypatch)
    path = tmp_path / f"ticks_{day}.csv.gz"
    before = path.read_bytes()
    exists, original_open = tr.Path.exists, gzip.open

    def unavailable(file, *args, **kwargs):
        if file == path:
            raise PermissionError("archive inaccessible")
        return original_open(file, *args, **kwargs)

    # Python 3.14 exists() may return False on any filesystem error.
    monkeypatch.setattr(tr.Path, "exists", lambda p: p != path and exists(p))
    monkeypatch.setattr(gzip, "open", unavailable)
    result = run(tr.run_cleanup(sqlite_db, retention_days=30, backup_dir=tmp_path, today=TODAY))
    assert result.days_failed and _count(sqlite_db) == 1
    assert path.read_bytes() == before
