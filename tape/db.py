"""Postgres access: connections and migrations."""

from __future__ import annotations

import logging
import time
from importlib import resources

import psycopg
from psycopg.rows import dict_row

log = logging.getLogger(__name__)

MIGRATE_LOCK = 0x7A9E_0000


def connect(dsn: str, autocommit: bool = False) -> psycopg.Connection:
    return psycopg.connect(dsn, autocommit=autocommit, row_factory=dict_row)


async def aconnect(dsn: str) -> psycopg.AsyncConnection:
    return await psycopg.AsyncConnection.connect(dsn, autocommit=True, row_factory=dict_row)


def migrate(dsn: str, wait_s: float = 240.0) -> list[str]:
    """Apply the migrations not yet applied. A migration that needs a table
    lock does not queue behind a long-running job (every writer would queue
    behind it in turn): it gives up after a few seconds and tries again, for
    up to `wait_s`."""
    give_up = time.monotonic() + wait_s
    while True:
        try:
            return _migrate(dsn)
        except (psycopg.errors.LockNotAvailable, psycopg.errors.DeadlockDetected) as e:
            if time.monotonic() > give_up:
                raise
            log.warning("migration is waiting for a table lock (%s); trying again", type(e).__name__)
            time.sleep(3)


def _migrate(dsn: str) -> list[str]:
    applied: list[str] = []
    with connect(dsn) as conn:
        # Every Vercel function migrates on start; the lock makes two that start together take turns.
        conn.execute("select pg_advisory_xact_lock(%s)", (MIGRATE_LOCK,))
        conn.execute(
            "create table if not exists schema_migrations (version text primary key, applied_at timestamptz not null default now())"
        )
        done = {r["version"] for r in conn.execute("select version from schema_migrations")}
        files = sorted(
            (f for f in resources.files("tape.migrations").iterdir() if f.name.endswith(".sql")),
            key=lambda f: f.name,
        )
        for f in files:
            version = f.name.removesuffix(".sql")
            if version in done:
                continue
            log.info("applying %s", f.name)
            conn.execute("set local lock_timeout = '4s'")
            conn.execute(f.read_text())
            conn.execute("insert into schema_migrations (version) values (%s)", (version,))
            applied.append(version)
        conn.commit()
    return applied
