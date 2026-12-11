"""Postgres suite: the metrics job, charts and the daily job on a synthetic
tape. Needs DATABASE_URL_TEST pointing at a disposable database (it is wiped).
"""

import dataclasses
import os
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from tape import daily, metrics
from tape.db import connect, migrate
from tape.settings import load

DSN = os.environ.get("DATABASE_URL_TEST")
pytestmark = pytest.mark.skipif(not DSN, reason="DATABASE_URL_TEST is unset")

T0 = datetime(2026, 10, 1, 0, tzinfo=UTC)
MARKETS = {
    "xyz:CRWV": ("xyz", "neoclouds", 30.0),
    "xyz:DRAM": ("xyz", "memory_price", 48.0),
    "xyz:NVDA": ("xyz", "silicon", 200.0),
}


@pytest.fixture
def s():
    base = load()
    env = dataclasses.replace(base.env, database_url=DSN, chart_store="db", telegram_token=None)
    # The seeded open interest is one side, and no change of method falls in the seeded hours.
    events = {**base.tape["events"], "warmup_hours": 0, "rebase_at": None}
    tape = {**base.tape, "events": events, "open_interest": {"sides": 1}}
    return dataclasses.replace(base, env=env, tape=tape)


@pytest.fixture
def conn(s):
    with connect(DSN) as c:
        c.execute("drop schema public cascade; create schema public;")
        c.commit()
    migrate(DSN)
    with connect(DSN) as c:
        yield c


def seed(conn, hours: int) -> None:
    for k, label, i in (("neoclouds", "Neoclouds", 0), ("memory_price", "Memory ETF", 1), ("silicon", "Silicon", 2)):
        conn.execute("insert into legs values (%s, %s, %s)", (k, label, i))
    for coin, (dex, leg, _) in MARKETS.items():
        conn.execute("insert into markets (coin, dex, leg) values (%s, %s, %s)", (coin, dex, leg))
    whales = [f"0xw{i:02d}" for i in range(60)]
    smalls = [f"0xs{i:03d}" for i in range(400)]
    for a in whales + smalls:
        conn.execute(
            "insert into addresses (address, first_fill, first_fill_complete) values (%s, %s, true)",
            (a, T0 - timedelta(days=60 if a.startswith("0xw") else 5)),
        )
        conn.execute("insert into address_dexes (address, dex, first_swept_hour) values (%s, 'xyz', %s)", (a, T0))
    for h in range(hours):
        hour = T0 + timedelta(hours=h)
        conn.execute(
            "insert into sweeps (hour, started_at, finished_at) values (%s, %s, %s)",
            (hour, hour, hour + timedelta(minutes=10)),
        )
        for coin, (_, _, mark) in MARKETS.items():
            # Whales drift from long to short CRWV over the window; small wallets take the other side.
            tilt = 1 - 2 * h / hours if coin == "xyz:CRWV" else 0.5
            rows = []
            for i, w in enumerate(whales):
                rows.append((w, 300_000 * tilt * (1 + i / 60)))
            whale_total = sum(r[1] for r in rows)
            for sm in smalls:
                rows.append((sm, -whale_total / len(smalls)))
            longs = sum(x for _, x in rows if x > 0)
            conn.execute(
                "insert into market_hours (coin, hour, oi, mark, oracle, funding) values (%s,%s,%s,%s,%s,%s)",
                (coin, hour, longs, mark, mark * 0.999, 0.00001),
            )
            with conn.cursor() as cur:
                cur.executemany(
                    "insert into snapshots (hour, coin, address, size) values (%s,%s,%s,%s)",
                    [(hour, coin, a, size) for a, size in rows if size],
                )
    conn.commit()


def test_metrics_charts_and_daily(conn, s):
    seed(conn, 31)
    done = metrics.run(conn, s)
    assert len(done) == 31
    cx = conn.execute(
        "select value, coverage from series where subject = 'complex' and metric = 'whale_net' order by hour desc limit 1"
    ).fetchone()
    assert cx["coverage"] == pytest.approx(1.0)
    whales = conn.execute("select count(*) n from address_days where whale_rank is not null").fetchone()["n"]
    assert whales >= 50
    crwv = conn.execute(
        """select value from series where subject = 'xyz:CRWV' and metric = 'whale_net_change'
           and value is not null order by hour desc limit 1"""
    ).fetchone()
    assert crwv["value"] < -0.5
    kinds = {r["kind"] for r in conn.execute("select distinct kind from charts")}
    assert {"home", "legs", "market", "card"} <= kinds
    png = conn.execute("select bytes from charts where kind = 'home' limit 1").fetchone()["bytes"]
    assert bytes(png[:8]) == b"\x89PNG\r\n\x1a\n"
    ev = {r["kind"] for r in conn.execute("select kind from events")}
    assert "whale_net_move" in ev and "whale_flip" in ev
    tops = conn.execute(
        "select count(*) n from top_positions where coin = 'xyz:CRWV' and hour = (select max(hour) from top_positions)"
    ).fetchone()["n"]
    assert tops == 50
    # The run is idempotent: nothing is pending, and recomputing an hour replaces its rows.
    assert metrics.run(conn, s) == []
    n0 = conn.execute("select count(*) n from series").fetchone()["n"]
    metrics.run(conn, s, [T0 + timedelta(hours=30)], render=False)
    assert conn.execute("select count(*) n from series").fetchone()["n"] == n0

    out = daily.run(s, day=datetime(2026, 10, 1).date(), send=False)
    assert out["posted"] and "Complex whale net" in out["caption"]
    assert conn.execute("select count(*) n from charts where kind = 'daily'").fetchone()["n"] == 1
    # 15:00 ET on Oct 1 is 19:00Z, inside the window: daily rows exist.
    assert conn.execute("select count(*) n from daily_series").fetchone()["n"] > 0


def test_daily_gap_when_coverage_low(conn, s):
    seed(conn, 22)
    conn.execute("update market_hours set oi = oi * 2")  # half the OI is now unseen
    conn.commit()
    metrics.run(conn, s, render=False)
    out = daily.run(s, day=datetime(2026, 10, 1).date(), send=False)
    assert out == {"posted": False, "reason": "coverage", "coverage": pytest.approx(0.5)}
    assert conn.execute("select count(*) n from daily_series").fetchone()["n"] == 0


def test_cohorts_recompute_until_coverage_clears(conn, s):
    seed(conn, 22)
    conn.execute("update market_hours set oi = oi * 2 where hour < %s", (T0 + timedelta(hours=20),))
    conn.commit()
    metrics.run(conn, s, render=False)
    meta = {r["key"]: r["meta"] for r in conn.execute("select key, meta from runs where job = 'cohorts'")}
    # T0 is 20:00 ET on Sep 30. Sep 30's set bootstraps at 00Z at 50% coverage and is
    # recomputed every hour through 18Z. Oct 1's set is first computed at 19Z (15:00 ET),
    # still at 50%, recomputed at 20Z when coverage is full, and then fixed.
    assert meta["2026-09-30"]["hour"] == "2026-10-01T18Z"
    assert meta["2026-10-01"] == {"hour": "2026-10-01T20Z", "coverage": pytest.approx(1.0)}


def _churn(conn, start, hours: int, addr="0xw00") -> None:
    """A market maker on CRWV: buy then sell 2 minutes later, 20 times an hour."""
    rows, tid = [], 1
    for h in range(hours):
        for k in range(20):
            t = start + timedelta(hours=h, minutes=3 * k)
            rows.append(("xyz:CRWV", tid, t, 30.0, 1.0, "B", addr, "0xother"))
            rows.append(("xyz:CRWV", tid + 1, t + timedelta(minutes=2), 30.0, 1.0, "A", "0xother", addr))
            tid += 2
    with conn.cursor() as cur:
        cur.executemany(
            "insert into fills (coin, tid, time, px, sz, side, buyer, seller) values (%s,%s,%s,%s,%s,%s,%s,%s)", rows
        )
    conn.commit()


def test_bots_need_a_day_of_fills(conn, s):
    seed(conn, 22)
    _churn(conn, T0, 21)  # 40 fills an hour over 21 hours: under a day observed at every hour
    metrics.run(conn, s, render=False)
    assert conn.execute("select count(*) n from address_days where is_bot").fetchone()["n"] == 0


def test_market_maker_is_a_bot_and_not_a_whale(conn, s):
    seed(conn, 22)
    _churn(conn, T0 - timedelta(days=2), 70)  # 960 fills a day, 2-minute holds, watched for 2+ days
    metrics.run(conn, s, render=False)
    r = conn.execute("select is_bot, whale_rank from address_days where address = '0xw00' order by day desc").fetchone()
    assert r["is_bot"] and r["whale_rank"] is None


def test_rollups_carry_what_raw_fills_did(conn, s):
    from tape import rollup
    from tape.cohorts import HOLD_EDGES, hist_median_floor

    seed(conn, 2)
    _churn(conn, T0 - timedelta(days=2), 48)
    assert rollup.fill_hours(conn) == 48
    h = conn.execute("select * from fill_hours where coin = 'xyz:CRWV' order by hour limit 1").fetchone()
    assert (h["low"], h["high"], h["fills"], h["volume_usd"]) == (30.0, 30.0, 40, 1200.0)
    assert rollup.fill_hours(conn) <= 3 * 1  # re-rolls only the last hours, and changes nothing
    assert conn.execute("select count(*) n from fill_hours").fetchone()["n"] == 48

    done = rollup.address_days(conn, s, upto=T0.date())
    assert len(done) == 7  # the bot rule's window, empty days included
    r = conn.execute(
        "select fills, hold_hist from address_fill_days where address = '0xw00' and day = %s",
        ((T0 - timedelta(days=1)).date(),),
    ).fetchone()
    assert r["fills"] == 960
    # Every round trip is 1 unit at $30 held 2 minutes: all of it in the 60-120 s bucket.
    assert r["hold_hist"][HOLD_EDGES.index(120)] == pytest.approx(480 * 30) and sum(r["hold_hist"]) == pytest.approx(
        480 * 30
    )
    assert hist_median_floor(r["hold_hist"]) == 60
    stats, days = rollup.bot_stats(conn, s, T0.date())
    assert days == 2 and stats["0xw00"][0] == 1920 and "0xother" in stats
    assert rollup.address_days(conn, s, upto=T0.date()) == []  # nothing rolled twice


def test_a_bad_hour_does_not_block_the_queue(conn, s, monkeypatch):
    seed(conn, 4)
    bad = T0 + timedelta(hours=1)
    real = metrics.run_hour

    def flaky(c, st, hour, graph=None):
        if hour == bad:
            raise RuntimeError("boom")
        return real(c, st, hour, graph)

    monkeypatch.setattr(metrics, "run_hour", flaky)
    # The seeded hours are months old; keep the housekeeping from rebuilding them away mid-test.
    monkeypatch.setattr(metrics.prune, "auto_compact", lambda *a, **k: [])
    assert len(metrics.run(conn, s, render=False)) == 3
    for _ in range(metrics.MAX_ATTEMPTS - 1):
        assert metrics.run(conn, s, render=False) == []
        assert metrics.pending_hours(conn) in ([bad], [])
    r = conn.execute("select ok, attempts from runs where job = 'metrics' and key = '2026-10-01T01Z'").fetchone()
    assert r == {"ok": False, "attempts": metrics.MAX_ATTEMPTS} and metrics.pending_hours(conn) == []
    # Out of time before the first hour: nothing starts, nothing is marked.
    monkeypatch.setattr(metrics, "run_hour", real)
    conn.execute("delete from runs where job = 'metrics'")
    conn.commit()
    assert metrics.run(conn, s, render=False, deadline=0.0) == []
    assert len(metrics.pending_hours(conn)) == 4


def _old_rows(conn, s, days_back: int):
    """Fills, snapshots and account rows from `days_back` days ago to now, one set every 6 hours."""
    from tape.timeutil import floor_hour, utcnow

    now = floor_hour(utcnow())
    conn.execute("insert into legs values ('neoclouds', 'Neoclouds', 0)")
    conn.execute("insert into markets (coin, dex, leg) values ('xyz:CRWV', 'xyz', 'neoclouds')")
    tid = 0
    for back in range(0, days_back * 24, 6):
        hour = now - timedelta(hours=back)
        conn.execute("insert into sweeps (hour, started_at, finished_at) values (%s, %s, %s)", (hour, hour, hour))
        conn.execute("insert into snapshots (hour, coin, address, size) values (%s, 'xyz:CRWV', '0xa', 1)", (hour,))
        conn.execute(
            "insert into accounts (hour, address, dex, account_value, margin_mode) values (%s, '0xa', 'xyz', 1, 'cross')",
            (hour,),
        )
        for _ in range(3):
            tid += 1
            conn.execute(
                "insert into fills (coin, tid, time, px, sz, buyer, seller) values ('xyz:CRWV', %s, %s, 30, 1, '0xa', '0xb')",
                (tid, hour - timedelta(minutes=5)),
            )
    conn.commit()
    return now


def test_open_interest_reported_on_both_sides_is_halved(conn, s):
    """Hyperliquid reports longs plus shorts: the same positions are twice the share of one side."""
    seed(conn, 1)
    one = {(r.subject, r.metric): r.value for r in metrics.run_hour(conn, s, T0)}
    conn.rollback()
    both = dataclasses.replace(s, tape={**s.tape, "open_interest": {"sides": 2}})
    two = {(r.subject, r.metric): r.value for r in metrics.run_hour(conn, both, T0)}
    conn.rollback()
    assert two[("complex", "coverage")] == pytest.approx(2 * one[("complex", "coverage")])
    assert two[("complex", "whale_net")] == pytest.approx(2 * one[("complex", "whale_net")])
    assert two[("complex", "oi_usd")] == pytest.approx(one[("complex", "oi_usd")] / 2)
    assert two[("xyz:CRWV", "funding")] == one[("xyz:CRWV", "funding")]
    assert two[("xyz:CRWV", "mark")] == one[("xyz:CRWV", "mark")]


def test_an_hour_whose_snapshot_is_gone_is_never_computed(conn, s):
    """Retention removed the rows but the flag was not set yet: computing it would publish zeros."""
    seed(conn, 4)
    conn.execute("update sweeps set positions = 500")
    conn.execute("delete from snapshots where hour = %s", (T0 + timedelta(hours=1),))
    conn.commit()
    assert T0 + timedelta(hours=1) not in metrics.pending_hours(conn)
    done = metrics.run(conn, s, render=False)
    assert len(done) == 3
    assert (
        conn.execute("select count(*) n from series where hour = %s", (T0 + timedelta(hours=1),)).fetchone()["n"] == 0
    )


def test_catch_up_does_not_reach_past_the_window(conn, s):
    seed(conn, 3)
    old = T0 - timedelta(hours=metrics.CATCH_UP_HOURS + 5)
    conn.execute("insert into sweeps (hour, started_at, finished_at) values (%s, %s, %s)", (old, old, old))
    conn.commit()
    assert old not in metrics.pending_hours(conn)


def test_a_backfilled_hour_leaves_position_since_and_events_alone(conn, s):
    seed(conn, 4)
    metrics.run(conn, s, render=False)
    since = conn.execute("select address, coin, sign, since_hour from position_since order by 1, 2").fetchall()
    events = conn.execute("select count(*) n from events").fetchone()["n"]
    assert since and events
    conn.execute("delete from events")
    conn.commit()
    # Recompute the second hour after the fourth: its series are rewritten, nothing else moves.
    metrics.run(conn, s, [T0 + timedelta(hours=1)], render=False)
    assert conn.execute("select address, coin, sign, since_hour from position_since order by 1, 2").fetchall() == since
    assert conn.execute("select count(*) n from events").fetchone()["n"] == 0
    assert conn.execute("select count(*) n from series where hour = %s", (T0 + timedelta(hours=1),)).fetchone()["n"]


def test_no_comparisons_across_a_change_of_method(conn, s):
    seed(conn, 30)
    rebase = T0 + timedelta(hours=26)
    s2 = dataclasses.replace(s, tape={**s.tape, "events": {**s.tape["events"], "rebase_at": rebase.isoformat()}})
    metrics.run(conn, s2, render=False)
    # Before the break the 24h change exists and events fire; from it, for a day, neither.
    before = conn.execute(
        "select count(value) n from series where metric = 'whale_net_change' and hour = %s",
        (rebase - timedelta(hours=1),),
    ).fetchone()["n"]
    after = conn.execute(
        "select count(value) n from series where metric = 'whale_net_change' and hour >= %s", (rebase,)
    ).fetchone()["n"]
    assert before > 0 and after == 0
    assert conn.execute("select count(*) n from events where time >= %s", (rebase,)).fetchone()["n"] == 0


def test_prune_deletes_past_retention_once_a_day(conn, s):
    from tape import prune, rollup
    from tape.timeutil import ET

    keep_fills, keep_hourly = int(s.t("retention", "fills_days")), int(s.t("retention", "snapshot_hourly_days"))
    now = _old_rows(conn, s, keep_hourly + 2)
    # A day inside the bot rule's window keeps its fills until it is rolled up; older days go at once.
    window = now.date() - timedelta(days=int(s.t("cohorts", "bot_lookback_days")))
    out = prune.run(conn, s)
    assert conn.execute("select min(time) t from fills").fetchone()["t"].date() == window
    rollup.address_days(conn, s, upto=now.date())
    out2 = prune.run(conn, s, force=True)
    assert out2["fills"] > 0 and "needs_compact" not in out2
    first = conn.execute("select min(time) t from fills").fetchone()["t"]
    assert now - timedelta(days=keep_fills + 1) <= first
    # Hourly snapshots past the window go, except each day's daily hour.
    old = conn.execute(
        "select hour from snapshots where hour < %s order by hour", (now - timedelta(days=keep_hourly),)
    ).fetchall()
    daily_hour = int(s.t("daily", "snapshot_hour_et"))
    assert all(r["hour"].astimezone(ET).hour == daily_hour for r in old)
    assert conn.execute("select count(*) n from sweeps where pruned").fetchone()["n"] == out["snapshots"] > 0
    assert "snapshots" not in out2  # the first pass took them
    assert (
        conn.execute("select count(*) n from accounts").fetchone()["n"]
        == (conn.execute("select count(*) n from snapshots").fetchone()["n"])
    )
    assert prune.run(conn, s) is None  # once a day
    # A pruned hour is never pending for metrics.
    assert all(
        h >= now - timedelta(days=keep_hourly) or h.astimezone(ET).hour == daily_hour
        for h in metrics.pending_hours(conn, limit=10_000)
    )


def test_backlog_waits_for_compact_and_compact_keeps_names(conn, s):
    from tape import prune, rollup

    now = _old_rows(conn, s, 20)
    rollup.address_days(conn, s, upto=now.date())
    before = conn.execute("select count(*) n from fills").fetchone()["n"]
    out = prune.run(conn, s)
    assert set(out["needs_compact"]) == {"fills", "snapshots", "accounts"}
    assert conn.execute("select count(*) n from fills").fetchone()["n"] == before
    names = {
        r["indexname"]
        for r in conn.execute("select indexname from pg_indexes where tablename in ('fills', 'snapshots', 'accounts')")
    }
    for t in ("fills", "snapshots", "accounts"):
        res = prune.compact(conn, s, t)
        assert res["rows_kept"] > 0
    after = conn.execute("select count(*) n from fills").fetchone()["n"]
    assert 0 < after < before
    assert names == {
        r["indexname"]
        for r in conn.execute("select indexname from pg_indexes where tablename in ('fills', 'snapshots', 'accounts')")
    }
    assert conn.execute("select count(*) n from pg_tables where tablename like '%%_compact'").fetchone()["n"] == 0
    # Writes still land, and the day's prune now has nothing held back.
    conn.execute("insert into fills (coin, tid, time, px, sz) values ('xyz:CRWV', 999999, now(), 30, 1)")
    conn.commit()
    assert "needs_compact" not in prune.run(conn, s, force=True)


def test_a_backlog_is_rebuilt_by_the_job_itself(conn, s):
    import time

    from tape import prune, rollup

    now = _old_rows(conn, s, 20)
    # Fills wait for the rollups; the snapshot tables do not.
    assert prune.backlogged(conn, s) == ["snapshots", "accounts"]
    rollup.address_days(conn, s, upto=now.date())
    assert prune.backlogged(conn, s) == ["fills", "snapshots", "accounts"]
    # Not with too little time left in the run.
    assert prune.auto_compact(conn, s, deadline=time.monotonic() + 30) == []
    done = prune.auto_compact(conn, s, deadline=time.monotonic() + 3600)
    assert [d["table"] for d in done] == ["fills", "snapshots", "accounts"]
    assert prune.backlogged(conn, s) == []
    first = conn.execute("select min(time) t from fills").fetchone()["t"]
    assert first >= now - timedelta(days=int(s.t("retention", "fills_days")) + 1)
    # The hours whose rows went are marked, and the day's ordinary pass has nothing held back.
    assert conn.execute("select count(*) n from sweeps where pruned").fetchone()["n"] > 0
    assert "needs_compact" not in prune.run(conn, s, force=True)


def test_migration_does_not_queue_behind_a_long_job(conn, monkeypatch):
    """A migration that needs a table lock gives up quickly and retries, so writers never queue behind it."""
    from tape import db as tdb

    conn.execute("delete from schema_migrations where version = '005_current_state'")
    conn.commit()
    holder = connect(DSN)
    holder.execute("select 1 from snapshots limit 1")  # an open transaction holding a read lock
    monkeypatch.setattr(tdb.time, "sleep", lambda _s: None)
    try:
        with pytest.raises(psycopg.errors.LockNotAvailable):
            tdb.migrate(DSN, wait_s=0)
    finally:
        holder.rollback()
        holder.close()
        conn.execute("insert into schema_migrations (version) values ('005_current_state') on conflict do nothing")
        conn.commit()
    assert tdb.migrate(DSN) == []
