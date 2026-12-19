"""Cloud copy of each brew, in Azure DocumentDB (MongoDB API).

SQLite stays the source of truth. A brew maps to one self-contained document keyed by its
started_at, which, unlike the local id, isn't reset when the database is. After every change
the brew's current state is pushed in the background, once: a failure is logged, not retried,
and the brew stays safe in SQLite. With BREWD_MONGO_URL unset, nothing is pushed.
`brewd.py --reprocess` runs without the service, so it doesn't push: re-derived metrics reach the
cloud with that brew's next change. A failed delete leaves the cloud copy behind.
Library items (bean details, recipe steps) aren't part of a brew's document.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import time
from datetime import datetime, timezone

import db

log = logging.getLogger("brewd.cloud")
URL = os.environ.get("BREWD_MONGO_URL", "")

SCHEMA_VERSION = 1
# foreign keys mean nothing off the Pi: the document carries the joined names instead
_LOCAL_KEYS = {"id", "started_at", "recipe_id", "bean_id", "water_id", "brewer_id", "grinder_id",
               "cloud_synced_at"}


def brew_document(con: sqlite3.Connection, started_at: str) -> dict | None:
    """The brew as it should be stored in the cloud, or None if it isn't in SQLite."""
    if con.in_transaction:          # the caller's transaction is already one snapshot
        return _read_document(con, started_at)
    con.execute("BEGIN")            # one snapshot: a reprocess mid-read must not mix versions
    try:
        return _read_document(con, started_at)
    finally:
        con.rollback()


def _read_document(con: sqlite3.Connection, started_at: str) -> dict | None:
    brew = db.row(con.execute(db.BREW_SELECT + " WHERE b.started_at = ?", (started_at,)).fetchone())
    if brew is None:
        return None
    doc = {"_id": started_at, "schema_version": SCHEMA_VERSION, "brew_id": brew["id"]}
    doc |= {k: v for k, v in brew.items() if v is not None and k not in _LOCAL_KEYS}
    doc["phases"] = [dict(p) for p in con.execute(
        "SELECT seq, kind, start_ms, end_ms, water_g, avg_flow_gps FROM phases "
        "WHERE brew_id = ? ORDER BY seq", (brew["id"],))]
    # raw samples as parallel arrays; exclusions stay in params, exactly as in SQLite
    rows = con.execute("SELECT t_ms, weight_g, flow_gps FROM samples WHERE brew_id = ? ORDER BY t_ms",
                       (brew["id"],)).fetchall()
    doc["samples"] = {k: [r[k] for r in rows] for k in ("t_ms", "weight_g", "flow_gps")}
    return doc


_brews = None
_lock = asyncio.Lock()      # one push at a time, so an older state of a brew never lands last
_tasks: set[asyncio.Task] = set()
_pending: set[str] = set()  # a brew already waiting needs no second push: it reads the latest state
_down_until = 0.0           # after a failure, skip pushes briefly instead of timing out on each
DOWN_S = 60


def _collection():
    global _brews
    if _brews is None:
        from pymongo import MongoClient      # only needed once the cloud copy is turned on
        # timeoutMS bounds the whole call, so a dead connection can't hold the lock for minutes
        _brews = MongoClient(URL, timeoutMS=15_000)["brewd"]["brews"]
    return _brews


def _sync(started_at: str) -> None:
    """Make the cloud document match SQLite: replace it, or delete it if the brew is gone."""
    with db.tx() as con:
        doc = brew_document(con, started_at)
    if doc is None:
        _collection().delete_one({"_id": started_at})
        return
    synced_at = datetime.now(timezone.utc).isoformat()
    _collection().replace_one({"_id": started_at}, doc | {"synced_at": synced_at}, upsert=True)
    with db.tx() as con:
        # mark it only if nothing changed while uploading; otherwise that change's push will
        con.execute("BEGIN IMMEDIATE")
        if brew_document(con, started_at) == doc:
            con.execute("UPDATE brews SET cloud_synced_at = ? WHERE started_at = ?", (synced_at, started_at))


async def _push(started_at: str) -> None:
    global _down_until
    async with _lock:
        _pending.discard(started_at)
        if time.monotonic() < _down_until:
            log.warning("cloud copy of brew %s skipped: cloud unreachable a moment ago", started_at)
            return
        try:
            await asyncio.to_thread(_sync, started_at)
        except Exception as e:  # noqa: BLE001 — the cloud copy must never break saving a brew
            log.warning("cloud copy of brew %s failed", started_at, exc_info=True)
            if _unreachable(e):
                _down_until = time.monotonic() + DOWN_S


def find_brews(brew_id: int | None = None, started_at: str | None = None) -> list[dict]:
    """Cloud copies by local id or by start time. Local ids get reused (a deleted latest brew, a
    rebuilt database), so an id can match several brews."""
    flt = {"_id": started_at} if started_at else {"brew_id": brew_id}
    return list(_collection().find(flt).sort("_id", -1).limit(10))


async def sync_now(started_ats: list[str]) -> dict:
    """Upload these brews now, in order; stop at the first sign the cloud is unreachable."""
    synced, failed = 0, []
    async with _lock:
        for started_at in started_ats:
            try:
                await asyncio.to_thread(_sync, started_at)
                synced += 1
            except Exception as e:  # noqa: BLE001 — report it, don't crash the tool
                log.warning("cloud copy of brew %s failed", started_at, exc_info=True)
                failed.append({"started_at": started_at, "error": f"{type(e).__name__}: {e}"[:200]})
                if _unreachable(e):
                    break
    return {"synced": synced, "failed": failed}


def _unreachable(e: Exception) -> bool:
    """A network outage, as opposed to one bad document or a malformed URL."""
    try:
        from pymongo.errors import ConfigurationError, ConnectionFailure, ExecutionTimeout, InvalidURI
    except ImportError:
        return False
    # offline, a mongodb+srv URL fails its DNS lookup as a ConfigurationError
    return (isinstance(e, (ConnectionFailure, ExecutionTimeout))
            or (isinstance(e, ConfigurationError) and not isinstance(e, InvalidURI)))


def push(started_at: str) -> None:
    """Copy a brew's current state to the cloud in the background. Call after any change."""
    if not URL or started_at in _pending:
        return
    _pending.add(started_at)
    t = asyncio.create_task(_push(started_at))
    _tasks.add(t)                       # the loop only keeps weak references to tasks
    t.add_done_callback(_tasks.discard)
