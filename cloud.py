"""Cloud copy of each brew, in Azure DocumentDB (MongoDB API).

SQLite stays the source of truth. A brew maps to one self-contained document keyed by its
started_at, which, unlike the local id, isn't reset when the database is. After every change
the brew's current state is pushed in the background, once: a failure is logged, not retried,
and the brew stays safe in SQLite. With BREWD_MONGO_URL unset, nothing is pushed.
`brewd.py --reprocess` runs without the service, so it doesn't push: re-derived metrics reach the
cloud with that brew's next change. A failed delete leaves the cloud copy behind.
Recipes and the bean/water/gear library are copied the same way, one document per item in
`brewd.library`; only items that changed since this process last uploaded them are sent.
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


def library_documents(con: sqlite3.Connection) -> dict[str, dict]:
    """Every recipe, bean, water and piece of gear as its cloud document, by _id ("bean:<name>")."""
    docs = {}
    for table, kind in (("beans", "bean"), ("waters", "water"), ("gear", "gear")):
        for r in con.execute(f"SELECT * FROM {table}"):
            d = {k: v for k, v in dict(r).items() if v is not None and k != "id"}
            if "kind" in d:
                d["gear_kind"] = d.pop("kind")       # grinder, brewer...; "kind" is the item's type
            docs[f"{kind}:{d['name']}"] = {"kind": kind, **d}
    for r in con.execute("SELECT r.*, b.name AS brewer, g.name AS grinder, w.name AS water FROM recipes r "
                         "LEFT JOIN gear b ON b.id = r.brewer_id LEFT JOIN gear g ON g.id = r.grinder_id "
                         "LEFT JOIN waters w ON w.id = r.water_id"):
        d = {k: v for k, v in db.row(r).items()
             if v is not None and k not in ("id", "brewer_id", "grinder_id", "water_id")}
        docs[f"recipe:{d['slug']}"] = {"kind": "recipe", **d}
    for key, d in docs.items():
        d.update(_id=key, schema_version=SCHEMA_VERSION)
    return docs


_db = None
_lock = asyncio.Lock()      # one push at a time, so an older state of a brew never lands last
_tasks: set[asyncio.Task] = set()
_pending: set[str] = set()  # a brew already waiting needs no second push: it reads the latest state
_down_until = 0.0           # after a failure, skip pushes briefly instead of timing out on each
DOWN_S = 60


_library_sent: dict[str, dict] = {}   # what this process last uploaded, so unchanged items stay put
LIBRARY = "library"                   # the push key for the whole library


def _database():
    global _db
    if _db is None:
        from pymongo import MongoClient      # only needed once the cloud copy is turned on
        # timeoutMS bounds the whole call, so a dead connection can't hold the lock for minutes
        _db = MongoClient(URL, timeoutMS=15_000)["brewd"]
    return _db


def _collection():
    return _database()["brews"]


def _library():
    return _database()["library"]


def _sync_library() -> int:
    """Upload the library items that changed since the last upload; returns how many."""
    with db.tx() as con:
        docs = library_documents(con)
    changed = [d for key, d in docs.items() if _library_sent.get(key) != d]
    if changed:
        from pymongo import ReplaceOne
        from pymongo.errors import BulkWriteError
        synced_at = datetime.now(timezone.utc).isoformat()
        try:
            # unordered: one rejected item mustn't hold back the rest
            _library().bulk_write([ReplaceOne({"_id": d["_id"]}, d | {"synced_at": synced_at}, upsert=True)
                                   for d in changed], ordered=False)
        except BulkWriteError as e:
            bad = {w["index"] for w in e.details.get("writeErrors", [])}
            _library_sent.update((d["_id"], d) for i, d in enumerate(changed) if i not in bad)
            raise
        _library_sent.update((d["_id"], d) for d in changed)
    return len(changed)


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


async def _push(key: str) -> None:
    global _down_until
    what = "the library" if key == LIBRARY else f"brew {key}"
    async with _lock:
        _pending.discard(key)
        if time.monotonic() < _down_until:
            log.warning("cloud copy of %s skipped: cloud unreachable a moment ago", what)
            return
        try:
            await asyncio.to_thread(_sync_library if key == LIBRARY else _sync,
                                    *(() if key == LIBRARY else (key,)))
        except Exception as e:  # noqa: BLE001 — the cloud copy must never break saving a brew
            log.warning("cloud copy of %s failed", what, exc_info=True)
            if _unreachable(e):
                _down_until = time.monotonic() + DOWN_S


def find_brews(brew_id: int | None = None, started_at: str | None = None) -> list[dict]:
    """Cloud copies by local id or by start time. Local ids get reused (a deleted latest brew, a
    rebuilt database), so an id can match several brews."""
    flt = {"_id": started_at} if started_at else {"brew_id": brew_id}
    return list(_collection().find(flt).sort("_id", -1).limit(10))


async def sync_now(started_ats: list[str]) -> dict:
    """Upload the changed library items and these brews now, in order; stop at the first sign the
    cloud is unreachable."""
    synced, failed = 0, []
    async with _lock:
        library = 0
        try:
            library = await asyncio.to_thread(_sync_library)
        except Exception as e:  # noqa: BLE001 — report it, don't crash the tool
            log.warning("cloud copy of the library failed", exc_info=True)
            failed.append({"library": True, "error": f"{type(e).__name__}: {e}"[:200]})
            if _unreachable(e):
                return {"library_synced": 0, "synced": 0, "failed": failed}
        for started_at in started_ats:
            try:
                await asyncio.to_thread(_sync, started_at)
                synced += 1
            except Exception as e:  # noqa: BLE001 — report it, don't crash the tool
                log.warning("cloud copy of brew %s failed", started_at, exc_info=True)
                failed.append({"started_at": started_at, "error": f"{type(e).__name__}: {e}"[:200]})
                if _unreachable(e):
                    break
    return {"library_synced": library, "synced": synced, "failed": failed}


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
    _schedule(started_at)


def push_library() -> None:
    """Copy library changes to the cloud in the background. Call after anything that can add or
    edit a recipe, bean, water or gear (naming a new one anywhere creates it)."""
    _schedule(LIBRARY)


def _schedule(key: str) -> None:
    if not URL or key in _pending:
        return
    _pending.add(key)
    t = asyncio.create_task(_push(key))
    _tasks.add(t)                       # the loop only keeps weak references to tasks
    t.add_done_callback(_tasks.discard)
