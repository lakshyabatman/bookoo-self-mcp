"""SQLite storage. Three layers: raw samples -> derived phases/metrics -> user context."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

DB_PATH = os.environ.get("BREWD_DB", "brews.db")

SCHEMA = """
PRAGMA journal_mode = WAL;          -- survives power cuts far better on SD cards
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS beans  (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL,
  roaster TEXT, origin TEXT, process TEXT, roast_date TEXT, notes TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS waters (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL,
  gh_ppm REAL, kh_ppm REAL, ca_ppm REAL, mg_ppm REAL, notes TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS gear   (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL,
  kind TEXT CHECK (kind IN ('machine','grinder','brewer','filter','basket','other')), notes TEXT,
  created_at TEXT);

CREATE TABLE IF NOT EXISTS recipes (
  id INTEGER PRIMARY KEY, slug TEXT UNIQUE NOT NULL, name TEXT,
  method TEXT CHECK (method IN ('espresso','pourover','switch','aeropress','immersion')),
  brewer_id INT REFERENCES gear, grinder_id INT REFERENCES gear, water_id INT REFERENCES waters,
  dose_g REAL, water_g REAL, temp_c REAL, grind_setting TEXT,
  steps TEXT,        -- JSON [{"kind":"bloom|pour","at_s":0,"to_g":50}, {"kind":"end","at_s":180}]
  notes TEXT, created_at TEXT);

CREATE TABLE IF NOT EXISTS armed (  -- the "next brew is..." slot; at most one row (id = 1)
  id INTEGER PRIMARY KEY CHECK (id = 1), recipe_id INT REFERENCES recipes,
  context TEXT, armed_at TEXT, expires_at TEXT);

CREATE TABLE IF NOT EXISTS brews (
  id INTEGER PRIMARY KEY,
  started_at TEXT NOT NULL UNIQUE,
  method TEXT, method_source TEXT DEFAULT 'auto',       -- auto | recipe | user
  recipe_id INT REFERENCES recipes,
  bean_id INT REFERENCES beans, water_id INT REFERENCES waters,
  brewer_id INT REFERENCES gear, grinder_id INT REFERENCES gear,
  grind_setting TEXT, dose_g REAL, water_temp_c REAL,
  duration_s REAL, final_weight_g REAL,
  params TEXT, metrics TEXT, adherence TEXT,             -- JSON
  rating INT, tds REAL, beverage_g REAL, tasting_notes TEXT,
  detector_version INT);

CREATE TABLE IF NOT EXISTS samples (
  brew_id INT REFERENCES brews ON DELETE CASCADE, t_ms INT, weight_g REAL, flow_gps REAL,
  PRIMARY KEY (brew_id, t_ms)) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS phases (
  brew_id INT REFERENCES brews ON DELETE CASCADE, seq INT, kind TEXT,
  start_ms INT, end_ms INT, water_g REAL, avg_flow_gps REAL,
  PRIMARY KEY (brew_id, seq));

CREATE INDEX IF NOT EXISTS brews_started ON brews (started_at);
"""

# Columns added after the first release. SQLite has no "ADD COLUMN IF NOT EXISTS", and the
# schema above only runs for a database that doesn't exist yet, so new columns have to be
# applied here or every Pi already running brewd would 500 on the new fields.
MIGRATIONS = {
    "brews": {"beverage_g": "REAL"},     # beverage weighed in the cup, for exact extraction yield
    "beans": {"created_at": "TEXT"},     # all four: so the retention sweep has an age to go on
    "waters": {"created_at": "TEXT"},
    "gear": {"created_at": "TEXT"},
    "recipes": {"created_at": "TEXT"},
}
# A row that already existed when its table gained created_at is dated TODAY, not left NULL and
# certainly not dated to the epoch: the retention sweep deletes past a cutoff, and back-dating a
# library built up over months would wipe it the first time the new code ran. Everything gets a
# full retention window from the upgrade.
BACKFILL_NOW = "created_at"


def stamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    return con


@contextmanager
def tx():
    con = connect()
    try:
        con.execute("PRAGMA foreign_keys = ON")
        yield con
        con.commit()
    finally:
        con.close()


def init() -> None:
    con = connect()
    con.executescript(SCHEMA)
    for table, cols in MIGRATIONS.items():
        have = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
        for name, decl in cols.items():
            if name not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                if name == BACKFILL_NOW:
                    con.execute(f"UPDATE {table} SET {name} = ? WHERE {name} IS NULL", (stamp(),))
    con.commit()
    con.close()


def row(r: sqlite3.Row | None) -> dict | None:
    if r is None:
        return None
    d = dict(r)
    for k in ("params", "metrics", "adherence", "steps", "context"):
        if isinstance(d.get(k), str):
            d[k] = json.loads(d[k])
    return d


def resolve(con: sqlite3.Connection, table: str, name: str | None, **extra) -> int | None:
    """Look up a bean/water/gear by name (case-insensitive); create it if missing."""
    if not name:
        return None
    r = con.execute(f"SELECT id FROM {table} WHERE lower(name) = lower(?)", (name,)).fetchone()
    if r:
        return r["id"]
    cols = ["name", "created_at", *extra]
    cur = con.execute(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                      (name, stamp(), *extra.values()))
    return cur.lastrowid
