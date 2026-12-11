"""Retention. The tape publishes series; the raw rows under them are kept only
as long as something reads them (config: `retention`).

  fills        a few days: the rollups (tape/rollup.py) carry what the bot rule
               and the stress replay need
  snapshots,   every hour for a week, then only each day's daily hour (the
  accounts     15:00 ET snapshot the daily chart and the stress test use)
  depth, books a little longer than the stress test's depth window

`run` deletes once a day. Deleting leaves the space inside the table for new
rows; it does not hand it back. `compact` rebuilds a table with only the rows
that are kept, which does. The metrics job rebuilds any table that is far past
its retention (`auto_compact`); `tape compact` does the same by hand.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta

from .rollup import rolled_days
from .settings import Settings
from .timeutil import utcnow

log = logging.getLogger("tape.prune")

PRUNE_LOCK = 0x7A9E_0004


def _daily_hour_clause(s: Settings) -> tuple[str, tuple]:
    """SQL (on a column named `hour`) that is true for the hours kept forever."""
    return "extract(hour from hour at time zone %s) = %s", (s.t("timezone"), int(s.t("daily", "snapshot_hour_et")))


def fills_cutoff(conn, s: Settings, now: datetime) -> datetime:
    """Fills older than this can go: past the retention window and already
    rolled up. A day that is not rolled yet holds the cutoff back."""
    days = int(s.t("retention", "fills_days"))
    want = (now - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
    first = conn.execute("select min(time) as t from fills").fetchone()["t"]
    if first is None:
        return want
    lookback = int(s.t("cohorts", "bot_lookback_days"))
    # Days inside the bot rule's window must be rolled before their fills go;
    # older days are past any use.
    need_from = max(first.date(), now.date() - timedelta(days=lookback))
    have = rolled_days(conn, need_from, want.date())
    d = need_from
    while d < want.date():
        if d not in have:
            return datetime(d.year, d.month, d.day, tzinfo=UTC)
        d += timedelta(days=1)
    return want


def keep_rules(conn, s: Settings, now: datetime | None = None) -> dict[str, tuple[str, tuple]]:
    """table -> (SQL predicate for the rows to keep, its parameters)."""
    now = now or utcnow()
    r = s.t("retention")
    daily_sql, daily_p = _daily_hour_clause(s)
    hourly = now - timedelta(days=int(r["snapshot_hourly_days"]))
    return {
        "fills": ("time >= %s", (fills_cutoff(conn, s, now),)),
        "snapshots": (f"(hour >= %s or {daily_sql})", (hourly, *daily_p)),
        "accounts": (f"(hour >= %s or {daily_sql})", (hourly, *daily_p)),
        "depth": ("time >= %s", (now - timedelta(days=int(r["depth_days"])),)),
        "books": ("hour >= %s", (now - timedelta(days=int(r["depth_days"])),)),
        "address_fill_days": ("day >= %s", ((now - timedelta(days=int(r["rollup_days"]))).date(),)),
    }


MAX_BACKLOG_DAYS = 10


def run(conn, s: Settings, deadline: float | None = None, force: bool = False) -> dict | None:
    """Delete what is past retention, once per UTC day. Returns rows deleted per
    table, or None when today's pass already ran.

    A table holding more than a few days beyond its retention (the first run
    on an old database) is left alone and reported: deleting weeks of rows in
    one statement is slow and frees nothing, and `tape compact` does it properly."""
    now = utcnow()
    today = now.date().isoformat()
    if not force and conn.execute("select 1 from runs where job = 'prune' and key = %s and ok", (today,)).fetchone():
        return None
    rules = keep_rules(conn, s, now)
    backlog = timedelta(days=MAX_BACKLOG_DAYS)
    out: dict = {}
    needs: list[str] = []

    def timed_out() -> bool:
        return deadline is not None and time.monotonic() > deadline

    for table, tcol in (("fills", "time"), ("depth", "time"), ("books", "hour"), ("address_fill_days", "day")):
        if timed_out():
            return out
        keep, params = rules[table]
        cutoff = params[0]
        first = conn.execute(f"select min({tcol}) as t from {table}").fetchone()["t"]
        if first is None or first >= cutoff:
            out[table] = 0
            continue
        if table in COMPACTABLE and cutoff - first > backlog:
            needs.append(table)
            continue
        out[table] = conn.execute(f"delete from {table} where not ({keep})", params).rowcount
        conn.commit()

    # Hourly snapshots: every hour past the window except each day's daily hour.
    daily_sql, daily_p = _daily_hour_clause(s)
    hourly = now - timedelta(days=int(s.t("retention", "snapshot_hourly_days")))
    hours = [
        r["hour"]
        for r in conn.execute(
            f"select hour from sweeps where not pruned and hour < %s and not ({daily_sql}) order by hour",
            (hourly, *daily_p),
        )
    ]
    if hours and hourly - hours[0] > backlog:
        needs += ["snapshots", "accounts"]
    elif hours and not timed_out():
        out["snapshots"] = conn.execute("delete from snapshots where hour = any(%s)", (hours,)).rowcount
        out["accounts"] = conn.execute("delete from accounts where hour = any(%s)", (hours,)).rowcount
        conn.execute("update sweeps set pruned = true where hour = any(%s)", (hours,))
        conn.commit()
    note = ", ".join(f"{t} {n}" for t, n in out.items())
    if needs:
        note += f"; over retention by more than {MAX_BACKLOG_DAYS} days, run `tape compact`: {' '.join(needs)}"
        log.warning("prune: %s hold a backlog; run `tape compact %s`", needs, " ".join(needs))
        out["needs_compact"] = needs
    conn.execute(
        """insert into runs (job, key, started_at, finished_at, ok, note) values ('prune', %s, now(), now(), true, %s)
           on conflict (job, key) do update set finished_at = now(), ok = true, note = excluded.note""",
        (today, note),
    )
    conn.commit()
    log.info("pruned: %s", out)
    return out


COMPACTABLE = ("fills", "snapshots", "accounts", "depth")


def compact(conn, s: Settings, table: str) -> dict:
    """Rebuild `table` with only the rows retention keeps, and swap it in.

    The bulk is copied without a lock; then the table is locked for the last
    few seconds of writes, the tail is copied and the names are swapped, so a
    writer waits instead of failing. Indexes and constraints come across with
    `like ... including all` and get the old names back."""
    if table not in COMPACTABLE:
        raise ValueError(f"compact handles {COMPACTABLE}, not {table}")
    keep, params = keep_rules(conn, s)[table]
    tcol = "hour" if table in ("snapshots", "accounts") else "time"
    new, old = f"{table}_compact", f"{table}_old"
    got = conn.execute("select pg_try_advisory_lock(%s) as ok", (PRUNE_LOCK,)).fetchone()["ok"]
    conn.commit()
    if not got:
        return {"table": table, "skipped": "another prune or compact is running"}
    try:
        before = conn.execute("select pg_total_relation_size(%s::regclass) as b", (table,)).fetchone()["b"]
        conn.execute(f"drop table if exists {new}")
        conn.execute(f"create table {new} (like {table} including all)")
        conn.commit()
        # Rows newer than the mark are copied under the lock. Snapshot tables
        # are written an hour at a time, so their mark sits a few hours back.
        mark = utcnow() - (timedelta(hours=3) if tcol == "hour" else timedelta(minutes=15))
        cur = conn.execute(f"insert into {new} select * from {table} where ({keep}) and {tcol} < %s", (*params, mark))
        copied = cur.rowcount
        conn.commit()
        conn.execute("set local lock_timeout = '20s'")
        conn.execute(f"lock table {table} in access exclusive mode")
        cur = conn.execute(
            f"insert into {new} select * from {table} where ({keep}) and {tcol} >= %s on conflict do nothing",
            (*params, mark),
        )
        copied += cur.rowcount
        names = [
            r["indexname"]
            for r in conn.execute("select indexname from pg_indexes where tablename = %s order by 1", (table,))
        ]
        conn.execute(f"alter table {table} rename to {old}")
        conn.execute(f"alter table {new} rename to {table}")
        conn.execute(f"drop table {old}")
        if table in ("snapshots", "accounts"):
            # In the same transaction as the swap: an hour whose rows just went
            # must never look computable to the metrics job.
            daily_sql, daily_p = _daily_hour_clause(s)
            conn.execute(
                f"update sweeps set pruned = true where not pruned and hour < %s and not ({daily_sql})",
                (params[0], *daily_p),
            )
        # `like` named the new indexes after the temporary table; give them the old names.
        fresh = [
            r["indexname"]
            for r in conn.execute("select indexname from pg_indexes where tablename = %s order by 1", (table,))
        ]
        for name in fresh:
            want = name.replace(new, table)
            want = {f"{table}_time_idx": f"{table}_time"}.get(want, want)
            if want != name and want in names:
                conn.execute(f'alter index "{name}" rename to "{want}"')
        conn.commit()
        conn.execute(f"analyze {table}")
        conn.commit()
        after = conn.execute("select pg_total_relation_size(%s::regclass) as b", (table,)).fetchone()["b"]
    finally:
        conn.rollback()
        conn.execute(f"drop table if exists {new}")
        conn.execute("select pg_advisory_unlock(%s)", (PRUNE_LOCK,))
        conn.commit()
    out = {"table": table, "rows_kept": copied, "bytes_before": before, "bytes_after": after}
    log.info("compacted: %s", out)
    return out


COMPACT_MIN_S = 300  # a rebuild is not started with less than this left before the deadline


def backlogged(conn, s: Settings, now: datetime | None = None) -> list[str]:
    """The tables holding more than MAX_BACKLOG_DAYS beyond their retention:
    the ones `run` leaves alone. Fills wait until the rollups have caught up,
    so one rebuild takes them all the way down to the retention window."""
    now = now or utcnow()
    rules = keep_rules(conn, s, now)
    backlog = timedelta(days=MAX_BACKLOG_DAYS)
    out = []
    for table in ("fills", "depth"):
        cutoff = rules[table][1][0]
        first = conn.execute(f"select min(time) as t from {table}").fetchone()["t"]
        if first is None or cutoff - first <= backlog:
            continue
        if table == "fills" and cutoff.date() < (now - timedelta(days=int(s.t("retention", "fills_days")))).date():
            continue
        out.append(table)
    daily_sql, daily_p = _daily_hour_clause(s)
    hourly = now - timedelta(days=int(s.t("retention", "snapshot_hourly_days")))
    for table in ("snapshots", "accounts"):
        first = conn.execute(
            f"""select min(hour) as t from sweeps where hour < %s and not ({daily_sql})
                  and exists (select 1 from {table} x where x.hour = sweeps.hour)""",
            (hourly, *daily_p),
        ).fetchone()["t"]
        if first is not None and hourly - first > backlog:
            out.append(table)
    return out


def auto_compact(conn, s: Settings, deadline: float | None = None) -> list[dict]:
    """Rebuild the tables that hold a backlog, while there is time for it. The
    metrics job calls this after its hours, so an old database shrinks to its
    steady size over the first few runs without anyone running `tape compact`."""
    out = []
    for table in backlogged(conn, s):
        if deadline is not None and deadline - time.monotonic() < COMPACT_MIN_S:
            log.info("compact %s: not enough time left in this run", table)
            break
        out.append(compact(conn, s, table))
    conn.commit()
    return out
