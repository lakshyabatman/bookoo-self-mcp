"""Cloud copy of each brew, for Azure DocumentDB (MongoDB API).

SQLite stays the source of truth. A brew maps to one self-contained document keyed by its
started_at. A timestamp can still repeat (the Pi has no clock battery), so each document also
carries db_id and brew_id, and an upload may only replace or delete a document whose db_id and
brew_id match its own.
Library items (bean details, recipe steps) are backed up separately, not embedded here.
"""
from __future__ import annotations

import sqlite3

import db

SCHEMA_VERSION = 1
# foreign keys mean nothing off the Pi: the document carries the joined names instead
_LOCAL_KEYS = {"id", "started_at", "recipe_id", "bean_id", "water_id", "brewer_id", "grinder_id"}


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
    db_id = con.execute("SELECT value FROM meta WHERE key = 'db_id'").fetchone()["value"]
    doc = {"_id": started_at, "schema_version": SCHEMA_VERSION, "db_id": db_id, "brew_id": brew["id"]}
    doc |= {k: v for k, v in brew.items() if v is not None and k not in _LOCAL_KEYS}
    doc["phases"] = [dict(p) for p in con.execute(
        "SELECT seq, kind, start_ms, end_ms, water_g, avg_flow_gps FROM phases "
        "WHERE brew_id = ? ORDER BY seq", (brew["id"],))]
    # raw samples as parallel arrays; exclusions stay in params, exactly as in SQLite
    rows = con.execute("SELECT t_ms, weight_g, flow_gps FROM samples WHERE brew_id = ? ORDER BY t_ms",
                       (brew["id"],)).fetchall()
    doc["samples"] = {k: [r[k] for r in rows] for k in ("t_ms", "weight_g", "flow_gps")}
    return doc
