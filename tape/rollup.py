"""Rollups of raw fills, so the fills themselves can be pruned after a few days.

  fill_hours         each market's traded range and volume per hour, computed in
                     the database (the stress replay reads its lows)
  address_fill_days  each address's fill count and round-trip holding times per
                     UTC day (the bot rule reads a week of them)

The second is the one pass over raw fills the tape makes, once per day: the
FIFO matching is done here, in time order, and only the day's totals are kept.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, date, datetime, timedelta

from .cohorts import HoldBook
from .settings import Settings
from .timeutil import floor_hour, utcnow

log = logging.getLogger("tape.rollup")

MIN_FILLS_STORED = 20  # an address with fewer fills in a day cannot matter to a 200-a-day rule


def fill_hours(conn, now: datetime | None = None) -> int:
    """Upsert every finished hour since the last one rolled (and the two before
    it, for fills backfilled late). Returns the rows written."""
    end = floor_hour(now or utcnow())
    last = conn.execute("select max(hour) as h from fill_hours").fetchone()["h"]
    if last is None:
        first = conn.execute("select min(time) as t from fills").fetchone()["t"]
        if first is None:
            return 0
        start = floor_hour(first)
    else:
        start = last - timedelta(hours=2)
    if start >= end:
        return 0
    cur = conn.execute(
        """insert into fill_hours (coin, hour, low, high, fills, volume_usd)
           select coin, date_trunc('hour', time), min(px), max(px), count(*), sum(px * sz)
           from fills where time >= %s and time < %s group by 1, 2
           on conflict (coin, hour) do update set
             low = least(fill_hours.low, excluded.low), high = greatest(fill_hours.high, excluded.high),
             fills = greatest(fill_hours.fills, excluded.fills),
             volume_usd = greatest(fill_hours.volume_usd, excluded.volume_usd)""",
        (start, end),
    )
    conn.commit()
    return cur.rowcount


def rolled_days(conn, since: date, until: date) -> dict[date, int]:
    """Days in [since, until] already rolled up, with the fills each had."""
    rows = conn.execute(
        "select key, meta from runs where job = 'rollup' and ok and key >= %s and key <= %s",
        (since.isoformat(), until.isoformat()),
    ).fetchall()
    return {date.fromisoformat(r["key"]): int((r["meta"] or {}).get("fills", 0)) for r in rows}


def roll_day(conn, day: date) -> tuple[int, int]:
    """One UTC day of fills into address_fill_days. Returns (fills, addresses stored)."""
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    books: dict[str, HoldBook] = {}
    n = 0
    # A server-side cursor: the day streams past once, in time order.
    with conn.cursor(name="roll_day") as cur:
        cur.itersize = 20_000
        cur.execute(
            """select coin, extract(epoch from time)::float8 as t, sz, px, buyer, seller
               from fills where time >= %s and time < %s order by time, tid""",
            (start, start + timedelta(days=1)),
        )
        for r in cur:
            n += 1
            for addr, delta in ((r["buyer"], r["sz"]), (r["seller"], -r["sz"])):
                if not addr:
                    continue
                b = books.get(addr)
                if b is None:
                    b = books[addr] = HoldBook()
                b.add(r["coin"], r["t"], delta, r["px"])
    keep = [(day, a, b.fills, b.hist) for a, b in books.items() if b.fills >= MIN_FILLS_STORED]
    with conn.cursor() as cur:
        cur.execute("delete from address_fill_days where day = %s", (day,))
        with cur.copy("copy address_fill_days (day, address, fills, hold_hist) from stdin") as cp:
            for row in keep:
                cp.write_row(row)
        cur.execute(
            """insert into runs (job, key, started_at, finished_at, ok, note, meta)
               values ('rollup', %s, now(), now(), true, %s, %s)
               on conflict (job, key) do update set finished_at = now(), ok = true, note = excluded.note,
                 meta = excluded.meta""",
            (
                day.isoformat(),
                f"{n} fills, {len(books)} addresses, {len(keep)} stored",
                json.dumps({"fills": n, "addresses": len(books), "stored": len(keep)}),
            ),
        )
    conn.commit()
    log.info("rolled %s: %d fills, %d addresses, %d stored", day, n, len(books), len(keep))
    return n, len(keep)


def address_days(conn, s: Settings, upto: date, deadline: float | None = None) -> list[date]:
    """Roll every finished UTC day in the bot rule's window before `upto` that
    is not rolled yet, newest first, until `deadline` (time.monotonic())."""
    lookback = int(s.t("cohorts", "bot_lookback_days"))
    today = utcnow().date()
    days = [upto - timedelta(days=k) for k in range(1, lookback + 1)]
    days = [d for d in days if d < today]
    if not days:
        return []
    have = rolled_days(conn, days[-1], days[0])
    done = []
    for d in days:
        if d in have:
            continue
        if deadline is not None and time.monotonic() > deadline:
            break
        roll_day(conn, d)
        done.append(d)
    return done


def bot_stats(conn, s: Settings, upto: date) -> tuple[dict[str, tuple[int, list[float]]], float]:
    """Each busy address's fills and summed holding-time histogram over the bot
    rule's window (the finished UTC days before `upto`), and the number of
    those days the tape was watching. Only addresses that could pass the
    fills-a-day test come back."""
    lookback = int(s.t("cohorts", "bot_lookback_days"))
    since, until = upto - timedelta(days=lookback), upto - timedelta(days=1)
    days = sum(1 for n in rolled_days(conn, since, until).values() if n > 0)
    if days <= 0:
        return {}, 0.0
    floor = float(s.t("cohorts", "bot_fills_per_day")) * days
    out: dict[str, tuple[int, list[float]]] = {}
    for r in conn.execute(
        """select address, fills, hold_hist from address_fill_days
           where day >= %(a)s and day <= %(b)s and address in (
             select address from address_fill_days where day >= %(a)s and day <= %(b)s
             group by address having sum(fills) > %(m)s)""",
        {"a": since, "b": until, "m": floor},
    ):
        n, hist = out.get(r["address"], (0, None))
        h = list(r["hold_hist"])
        out[r["address"]] = (n + r["fills"], h if hist is None else [x + y for x, y in zip(hist, h, strict=True)])
    return out, float(days)
