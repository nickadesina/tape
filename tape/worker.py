"""The tape's jobs as bounded functions, for Vercel (see tape/web.py and vercel.json).

A box runs `tape index` forever. Vercel functions stop after maxDuration, so
the same work is cut into pieces that each finish in time:

  shift   every 10 min, lasting ~11.5: the WebSocket and every background loop.
          Consecutive shifts overlap, so the trade feed always has a listener;
          fills are keyed on (coin, tid), so the overlap writes nothing twice.
  sweep   every 15 min: re-read the addresses that traded since their last
          read and take the hour's snapshot (resumable if one invocation is
          not enough), run metrics and charts, then spend the rest of the
          invocation rotating through the addresses that did not trade.
  daily   16:00 ET (two UTC schedules; only the one that lands on 16:00 ET runs).
  stress  Sunday 16:30 ET, after the 15:00 ET sweep and before Asia opens
          (two UTC schedules; only the one that lands on 16:xx ET runs).
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import time
from datetime import date

from . import cli, daily, metrics
from .db import aconnect, connect, migrate
from .indexer import Indexer
from .settings import Settings
from .timeutil import ET, floor_hour, utcnow

log = logging.getLogger("tape.worker")

# Commands the task endpoint may run. `index` is the long-running process and
# has no place in a function.
TASKS = {
    "migrate",
    "universe",
    "metrics",
    "render",
    "daily",
    "alerts",
    "event-posted",
    "match",
    "seed-leaderboard",
    "status",
    "stress",
    "stress-replay",
    "stress-release",
    "graph",
    "candles",
    "rollup",
    "prune",
    "compact",
}


def _budget(s: Settings) -> float:
    ix = s.t("indexer")
    return float(ix["info_weight_per_minute"]) * float(ix["budget_fraction"])


async def shift(s: Settings) -> dict:
    v = s.t("vercel")
    started = time.monotonic()
    await asyncio.to_thread(migrate, s.env.database_url)
    conn = await aconnect(s.env.database_url)
    wconn = await aconnect(s.env.database_url)
    ix = Indexer(s, conn, wconn)
    try:
        return await ix.run_shift(
            # A migration that had to wait comes out of the shift, not on top of it.
            seconds=max(120.0, float(v["shift_s"]) - (time.monotonic() - started)),
            overlap=float(v["shift_overlap_s"]),
            budget=_budget(s) * (1 - float(v["sweep_budget_share"])),
        )
    finally:
        await ix.info.close()
        with contextlib.suppress(Exception):
            await conn.close()
        with contextlib.suppress(Exception):
            await wconn.close()


def _metrics(s: Settings, deadline: float) -> list[str] | str:
    try:
        with connect(s.env.database_url) as c:
            return [h.isoformat() for h in metrics.run(c, s, deadline=deadline)]
    except Exception as e:
        log.exception("metrics failed")
        return f"failed: {type(e).__name__}: {e}"


async def sweep(s: Settings, started: float | None = None) -> dict:
    """Advance this hour's sweep; when its snapshot is taken, compute metrics
    and rotate through the pairs that did not trade, side by side."""
    started = started or time.monotonic()
    v = s.t("vercel")
    await asyncio.to_thread(migrate, s.env.database_url)
    offset = float(s.t("indexer", "sweep_offset_s"))
    now = utcnow()
    hour = floor_hour(now)
    wait = offset - (now - hour).total_seconds()
    if wait > 0:
        await asyncio.sleep(wait)
    stop = started + float(v["sweep_stop_s"])
    conn = await aconnect(s.env.database_url)
    ix = Indexer(s, conn, conn)
    ix.bucket.set_rate(_budget(s) * float(v["sweep_budget_share"]))
    out: dict = {"hour": hour.isoformat()}
    try:
        await ix.load_universe()
        done = await ix.sweep_step(hour, deadline=stop)
        out["sweep"] = {True: "finished", False: "stopped for time", None: "locked"}[done]
        # Metrics run in a thread on their own connection while the rotation
        # uses the rest of the invocation. Pending hours are computed whether or
        # not this invocation finished the sweep (a catch-up).
        jobs = [asyncio.to_thread(_metrics, s, started + float(v["metrics_stop_s"]))]
        if done:
            jobs.append(ix.refresh_step(deadline=stop))
        got = await asyncio.gather(*jobs)
        out["metrics"] = got[0]
        if done:
            out["rotation"] = got[1]
    finally:
        await ix.info.close()
        with contextlib.suppress(Exception):
            await conn.close()
    log.info("sweep job: %s", out)
    return out


def daily_job(s: Settings, force: bool = False) -> dict:
    now_et = utcnow().astimezone(ET)
    if not force and now_et.hour != 16:
        return {"skipped": f"it is {now_et:%H:%M} ET, not 16:00"}
    day: date = now_et.date()
    with connect(s.env.database_url) as conn:
        sent = conn.execute(
            "select 1 from runs where job = 'daily' and key = %s and finished_at is not null", (day.isoformat(),)
        ).fetchone()
    if sent and not force:
        return {"skipped": f"daily for {day} already ran"}
    return daily.run(s, day, send=True)


def task(args: list[str]) -> dict:
    """Run one CLI command and return what it printed."""
    if not args or args[0] not in TASKS:
        return {"error": f"task must be one of {sorted(TASKS)}"}
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    code = 0
    try:
        with contextlib.redirect_stdout(buf):
            cli.main(args)
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1
    except Exception as e:
        log.exception("task %s failed", args)
        buf.write(f"\n{type(e).__name__}: {e}\n")
        code = 1
    finally:
        root.removeHandler(handler)
    return {"args": args, "exit": code, "output": buf.getvalue()}
