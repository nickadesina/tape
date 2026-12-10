"""The Vercel worker: the resumable sweep, shift start-up state, the task and
HTTP endpoints. Needs DATABASE_URL_TEST (a disposable database; it is wiped)."""

import asyncio
import dataclasses
import json
import os
from datetime import timedelta

import psycopg
import pytest

from tape import indexer as indexer_mod
from tape import web, worker
from tape.db import aconnect, connect, migrate
from tape.fills import Fill
from tape.indexer import SWEEP_LOCK, Indexer
from tape.settings import load
from tape.timeutil import floor_hour, utcnow

DSN = os.environ.get("DATABASE_URL_TEST")
pytestmark = pytest.mark.skipif(not DSN, reason="DATABASE_URL_TEST is unset")

CTX = {"markPx": "30", "openInterest": "1000", "oraclePx": "30", "funding": "0.0001", "premium": "0", "dayNtlVlm": "1"}


class FakeInfo:
    """Hyperliquid's info endpoint, one market. Every address is long 1.5
    unless `sizes` says otherwise (0 is flat)."""

    weight_spent = 0

    def __init__(self):
        self.calls = 0
        self.read: list[str] = []
        self.sizes: dict[str, float] = {}

    async def perp_dexs(self):
        return [None, {"name": "xyz"}, {"name": "io"}]

    async def meta_and_ctxs(self, dex):
        if dex != "xyz":
            return [{"universe": []}, []]
        return [{"universe": [{"name": "xyz:CRWV", "maxLeverage": 10, "szDecimals": 2}]}, [CTX]]

    async def clearinghouse_state(self, user, dex, priority=0):
        self.calls += 1
        self.read.append(user)
        size = self.sizes.get(user, 1.5)
        if not size:
            return {"assetPositions": [], "marginSummary": {"accountValue": "0"}}
        pos = {
            "coin": "xyz:CRWV",
            "szi": str(size),
            "entryPx": "30",
            "leverage": {"value": 5, "type": "cross"},
            "liquidationPx": "20",
            "positionValue": str(abs(size) * 30),
        }
        return {
            "assetPositions": [{"position": pos}],
            "marginSummary": {"accountValue": "100", "totalMarginUsed": "9", "totalNtlPos": str(abs(size) * 30)},
            "crossMarginSummary": {"accountValue": "100"},
            "crossMaintenanceMarginUsed": "2",
            "withdrawable": "50",
        }

    async def close(self):
        pass


@pytest.fixture
def s(monkeypatch):
    monkeypatch.setenv("DATABASE_URL_UNPOOLED", DSN)
    base = load()
    env = dataclasses.replace(base.env, database_url=DSN, chart_store="db", telegram_token=None)
    # The sweep takes its snapshot by sweep_finish_min past the hour; the tests run at any minute.
    tape = {**base.tape, "indexer": {**base.tape["indexer"], "sweep_finish_min": 10_000, "refresh_min_age_min": 0}}
    return dataclasses.replace(base, env=env, tape=tape)


@pytest.fixture
def db(s):
    with connect(DSN) as c:
        c.execute("drop schema public cascade; create schema public;")
        c.commit()
    migrate(DSN)


def seed_pairs(n: int) -> None:
    """Pairs the WebSocket saw trade a minute ago and nothing has read yet."""
    now = utcnow() - timedelta(minutes=1)
    with connect(DSN) as c:
        for i in range(n):
            a = f"0xa{i:04d}"
            c.execute("insert into addresses (address, last_fill) values (%s, %s)", (a, now))
            c.execute("insert into address_dexes (address, dex, last_fill) values (%s, 'xyz', %s)", (a, now))
        c.commit()


async def indexer(s) -> tuple[Indexer, object]:
    conn = await aconnect(DSN)
    ix = Indexer(s, conn, conn)
    await ix.info.close()
    ix.info = FakeInfo()
    await ix.load_universe()
    return ix, conn


def one(sql: str, *params):
    with connect(DSN) as c:
        return c.execute(sql, params).fetchone()


def test_sweep_resumes_where_it_stopped(s, db, monkeypatch):
    seed_pairs(450)
    hour = floor_hour(utcnow())
    ticks = iter(range(15, 10_000, 15))
    monkeypatch.setattr(indexer_mod, "_clock", lambda: next(ticks))

    async def go():
        ix, conn = await indexer(s)
        ix.bucket.set_rate(1e9)  # the time check then reserves just its 20 s margin
        try:
            # 15 + 20 fits under 40; 30 + 20 does not: exactly one chunk.
            first = await ix.sweep_step(hour, deadline=40)
            mid = one("select count(*) n from positions")["n"]
            unfinished = one("select finished_at from sweeps where hour = %s", hour)
            second = await ix.sweep_step(hour, deadline=None)
            again = await ix.sweep_step(hour, deadline=None)
            return first, mid, unfinished, second, again, ix.info.calls
        finally:
            await conn.close()

    first, mid, unfinished, second, again, calls = asyncio.run(go())
    assert first is False and mid == indexer_mod.SWEEP_CHUNK and unfinished["finished_at"] is None
    assert second is True and again is True
    assert calls == 450  # nothing read twice
    sw = one("select * from sweeps where hour = %s", hour)
    assert sw["finished_at"] is not None and sw["addresses"] == 450 and sw["positions"] == 450 and sw["errors"] == 0
    assert sw["known"] == 450
    assert one("select count(*) n from snapshots where hour = %s and as_of is not null", hour)["n"] == 450
    assert one("select count(*) n from accounts where hour = %s", hour)["n"] == 450
    assert one("select count(*) n from address_dexes where swept_at is null or notional <> 45")["n"] == 0
    assert one("select count(*) n from market_hours where hour = %s", hour)["n"] == 1


def test_only_pairs_that_traded_are_read_again(s, db):
    """The second hour reads the one pair with a fill since its last read; the
    snapshot still holds everyone, the rest carried forward."""
    seed_pairs(5)
    hour = floor_hour(utcnow())

    async def go():
        ix, conn = await indexer(s)
        try:
            assert await ix.sweep_step(hour - timedelta(hours=1), deadline=None) is True
            with connect(DSN) as c:
                c.execute("update address_dexes set last_fill = now() + interval '1 second' where address = '0xa0002'")
                c.commit()
            ix.info.read.clear()
            ix.info.sizes["0xa0002"] = -4.0
            assert await ix.sweep_step(hour, deadline=None) is True
            return list(ix.info.read)
        finally:
            await conn.close()

    assert asyncio.run(go()) == ["0xa0002"]
    with connect(DSN) as c:
        rows = {
            r["address"]: r for r in c.execute("select address, size, as_of from snapshots where hour = %s", (hour,))
        }
        sw = c.execute("select addresses, positions, known from sweeps where hour = %s", (hour,)).fetchone()
    assert len(rows) == 5 and rows["0xa0002"]["size"] == -4.0 and rows["0xa0001"]["size"] == 1.5
    assert rows["0xa0002"]["as_of"] > rows["0xa0001"]["as_of"]
    assert sw == {"addresses": 1, "positions": 5, "known": 5}


def test_a_closed_position_leaves_the_snapshot(s, db):
    seed_pairs(2)
    hour = floor_hour(utcnow())

    async def go():
        ix, conn = await indexer(s)
        try:
            await ix.sweep_step(hour - timedelta(hours=1), deadline=None)
            with connect(DSN) as c:
                c.execute("update address_dexes set last_fill = now() + interval '1 second' where address = '0xa0000'")
                c.commit()
            ix.info.sizes["0xa0000"] = 0
            await ix.sweep_step(hour, deadline=None)
        finally:
            await conn.close()

    asyncio.run(go())
    assert one("select count(*) n from snapshots where hour = %s", hour)["n"] == 1
    assert one("select count(*) n from accounts where hour = %s", hour)["n"] == 1
    assert one("select notional from address_dexes where address = '0xa0000'")["notional"] == 0


def test_holders_and_flat_pairs_are_stored_together(s, db):
    """One chunk with a pair that holds nothing next to pairs that do: the notionals go to Postgres as one type."""
    seed_pairs(3)
    hour = floor_hour(utcnow())

    async def go():
        ix, conn = await indexer(s)
        ix.info.sizes["0xa0001"] = 0
        try:
            await ix.sweep_step(hour, deadline=None)
        finally:
            await conn.close()

    asyncio.run(go())
    assert one("select count(*) n from snapshots where hour = %s", hour)["n"] == 2
    assert one("select count(*) n from address_dexes where swept_at is not null and notional = 0")["n"] == 1


def test_snapshot_is_taken_on_time_with_pairs_still_due(s, db):
    """Past sweep_finish_min the snapshot is taken with what is known; the pairs still due go to the rotation."""
    seed_pairs(3)
    late = dataclasses.replace(s, tape={**s.tape, "indexer": {**s.tape["indexer"], "sweep_finish_min": -1}})
    hour = floor_hour(utcnow())

    async def go():
        ix, conn = await indexer(late)
        try:
            done = await ix.sweep_step(hour, deadline=None)
            calls = ix.info.calls
            rot = await ix.refresh_step(deadline=None)
            return done, calls, rot
        finally:
            await conn.close()

    done, calls, rot = asyncio.run(go())
    assert done is True and calls == 0
    assert one("select finished_at from sweeps where hour = %s", hour)["finished_at"] is not None
    # Never-read pairs are not the rotation's: the next sweep (or discovery) reads them.
    assert rot == {"read": 0, "errors": 0}


def test_rotation_reads_the_most_overdue_first(s, db):
    seed_pairs(4)
    hour = floor_hour(utcnow())

    async def go():
        ix, conn = await indexer(s)
        try:
            await ix.sweep_step(hour, deadline=None)
            with connect(DSN) as c:
                # Read an hour ago: a flat pair, a holder, a large holder; and a pair that traded since.
                c.execute("update address_dexes set swept_at = now() - interval '1 hour', last_fill = null")
                c.execute("update address_dexes set notional = 0 where address = '0xa0000'")
                c.execute("update address_dexes set notional = 5e6 where address = '0xa0002'")
                c.execute("update address_dexes set last_fill = now() where address = '0xa0003'")
                c.commit()
            order = [a for a, _ in await ix.stale_pairs(10)]
            ix.info.read.clear()
            out = await ix.refresh_step(deadline=None)
            return order, out, sorted(ix.info.read)
        finally:
            await conn.close()

    order, out, read = asyncio.run(go())
    assert order == ["0xa0003", "0xa0002", "0xa0001", "0xa0000"]
    assert out == {"read": 4, "errors": 0} and read == ["0xa0000", "0xa0001", "0xa0002", "0xa0003"]
    assert one("select count(*) n from address_dexes where swept_at < now() - interval '1 minute'")["n"] == 0


def test_a_failed_read_keeps_the_old_state(s, db):
    seed_pairs(2)
    hour = floor_hour(utcnow())

    async def go():
        ix, conn = await indexer(s)
        try:
            await ix.sweep_step(hour - timedelta(hours=1), deadline=None)
            with connect(DSN) as c:
                c.execute("update address_dexes set last_fill = now() + interval '1 second'")
                c.commit()
            real = ix.info.clearinghouse_state

            async def flaky(user, dex, priority=0):
                if user == "0xa0001":
                    raise RuntimeError("boom")
                return await real(user, dex, priority)

            ix.info.clearinghouse_state = flaky
            return await ix.sweep_step(hour, deadline=None)
        finally:
            await conn.close()

    assert asyncio.run(go()) is True
    sw = one("select addresses, requests, errors, positions from sweeps where hour = %s", hour)
    assert sw == {"addresses": 1, "requests": 2, "errors": 1, "positions": 2}  # the old position is carried


def test_sweep_yields_to_a_running_sweeper(s, db):
    seed_pairs(3)
    hour = floor_hour(utcnow())
    holder = psycopg.connect(DSN, autocommit=True)
    holder.execute("select pg_advisory_lock(%s)", (SWEEP_LOCK,))

    async def go():
        ix, conn = await indexer(s)
        try:
            return await ix.sweep_step(hour, deadline=None), await ix.refresh_step(deadline=None), ix.info.calls
        finally:
            await conn.close()

    try:
        assert asyncio.run(go()) == (None, None, 0)
    finally:
        holder.close()


def test_new_sweep_closes_an_abandoned_one(s, db):
    seed_pairs(2)
    hour = floor_hour(utcnow())
    with connect(DSN) as c:
        for back in (1, 5):
            c.execute("insert into sweeps (hour, started_at) values (%s, %s)", (hour - timedelta(hours=back), utcnow()))
        c.commit()

    async def go():
        ix, conn = await indexer(s)
        try:
            return await ix.sweep_step(hour, deadline=None)
        finally:
            await conn.close()

    assert asyncio.run(go()) is True
    with connect(DSN) as c:
        hours = [r["hour"] for r in c.execute("select hour from sweeps where finished_at is not null order by 1")]
        open_ = c.execute("select count(*) n from sweeps where finished_at is null").fetchone()["n"]
    # The hour before is closed with a snapshot; the one five hours back has none worth the label and is dropped.
    assert open_ == 0 and hours == [hour - timedelta(hours=1), hour]


def test_shift_starts_from_current_state_plus_later_fills(s, db):
    seed_pairs(2)
    read_at = utcnow() - timedelta(minutes=20)
    with connect(DSN) as c:
        c.execute("update address_dexes set swept_at = %s where address = '0xa0000'", (read_at,))
        c.execute(
            """insert into positions (address, coin, dex, size, liq_px, as_of)
               values ('0xa0000', 'xyz:CRWV', 'xyz', 2.0, 20, %s)""",
            (read_at,),
        )
        for tid, (t, buyer, seller) in enumerate(
            [(read_at - timedelta(minutes=1), "0xa0000", "0xb"), (read_at + timedelta(minutes=1), "0xb", "0xa0000")]
        ):
            c.execute(
                """insert into fills (coin, tid, time, px, sz, buyer, seller, source)
                   values ('xyz:CRWV', %s, %s, 30, 0.5, %s, %s, 'ws')""",
                (tid, t, buyer, seller),
            )
        c.commit()

    async def go():
        ix, conn = await indexer(s)
        try:
            await ix.load_state()
            return (
                ix.positions[("0xa0000", "xyz:CRWV")],
                ix.liq_px[("0xa0000", "xyz:CRWV")],
                ("0xa0000", "xyz") in ix.exact,
                ("0xa0001", "xyz") in ix.unknown,
                ix.discover_q.qsize(),
            )
        finally:
            await conn.close()

    # 2.0 when read; the fill before the read is already in it, the sale after it is replayed.
    # The pair nothing has read yet is unknown and queued for discovery.
    assert asyncio.run(go()) == (1.5, 20, True, True, 1)


def test_writer_reports_only_new_pairs_and_discovery_stores_them(s, db):
    seed_pairs(1)
    now = utcnow()

    def fill(tid, buyer, seller):
        return Fill("xyz:CRWV", tid, int(now.timestamp() * 1000), 30.0, 1.0, "B", buyer, seller, "0x0", "ws")

    async def go():
        ix, conn = await indexer(s)
        try:
            await ix.write_fills([fill(1, "0xa0000", "0xnew1"), fill(2, "0xnew2", "0xa0000")])
            first = sorted(ix.unknown)
            await ix.write_fills([fill(3, "0xnew1", "0xnew2")])
            queued = ix.discover_q.qsize()
            task = asyncio.create_task(ix.discover_loop())
            while ix.unknown:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            task.cancel()
            return first, queued
        finally:
            await conn.close()

    first, queued = asyncio.run(go())
    assert first == [("0xnew1", "xyz"), ("0xnew2", "xyz")] and queued == 2
    assert one("select count(*) n from positions where address like '0xnew%%'")["n"] == 2
    r = one("select swept_at, first_swept_hour, notional from address_dexes where address = '0xnew1'")
    # Read outside the hourly sweep: first in the next hour's snapshot.
    assert r["swept_at"] is not None and r["first_swept_hour"] == floor_hour(now) + timedelta(hours=1)
    assert r["notional"] == 45


def test_event_on_an_unloaded_pair_waits_for_the_database(s, db):
    """A pair that held nothing at start is not in memory. An event on it is
    raised if the database says it had been read (it was flat), and dropped if
    it had never been read (its earlier position is unknown)."""
    seed_pairs(2)
    with connect(DSN) as c:
        c.execute("update address_dexes set swept_at = now() - interval '1 hour' where address = '0xa0000'")
        c.execute(
            "insert into sweeps (hour, started_at, finished_at) values (now() - interval '3 days', now(), now() - interval '3 days')"
        )
        c.commit()
    now = utcnow()

    async def go():
        ix, conn = await indexer(s)
        try:
            await ix.load_state()
            ix.unknown.clear()  # as if discovery had not flagged 0xa0001 yet
            for tid, buyer in enumerate(["0xa0000", "0xa0001"]):
                ix.apply_fill(
                    Fill("xyz:CRWV", tid, int(now.timestamp() * 1000), 30.0, 100_000.0, "B", buyer, None, "0x0", "ws")
                )
            task = asyncio.create_task(ix.check_loop())
            while not ix.check_q.empty():
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            task.cancel()
            return [ix.event_q.get_nowait().address for _ in range(ix.event_q.qsize())], sorted(ix.unknown)
        finally:
            await conn.close()

    raised, unknown = asyncio.run(go())
    assert raised == ["0xa0000"] and unknown == [("0xa0001", "xyz")]


def test_task_runs_a_cli_command(s, db):
    out = worker.task(["status"])
    assert out["exit"] == 0 and "sweeps:" in out["output"]
    assert "error" in worker.task(["index"])


def _call(path: str, method="GET", headers=None, body=b""):
    sent = []

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(msg):
        sent.append(msg)

    scope = {
        "type": "http",
        "path": path,
        "method": method,
        "query_string": b"",
        "headers": [(k.encode(), v.encode()) for k, v in (headers or {}).items()],
    }
    asyncio.run(web.app(scope, receive, send))
    return sent[0]["status"], json.loads(sent[1]["body"])


def test_http_auth_and_task(s, db, monkeypatch):
    monkeypatch.setenv("CRON_SECRET", "sekrit")
    assert _call("/api/health")[0] == 200
    assert _call("/api/shift")[0] == 401
    assert _call("/api/shift", headers={"authorization": "Bearer wrong"})[0] == 401
    status, out = _call(
        "/api/task", "POST", {"authorization": "Bearer sekrit"}, json.dumps({"args": ["status"]}).encode()
    )
    assert status == 200 and out["exit"] == 0
    assert _call("/api/nope", headers={"authorization": "Bearer sekrit"})[0] == 404


def test_daily_runs_only_at_16_et(s, db):
    out = worker.daily_job(s)
    from tape.timeutil import ET

    if utcnow().astimezone(ET).hour != 16:
        assert "skipped" in out
