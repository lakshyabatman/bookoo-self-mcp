"""SQLite storage. Three layers: raw samples -> derived phases/metrics -> user context."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager

DB_PATH = os.environ.get("BREWD_DB", "brews.db")

SCHEMA = """
PRAGMA journal_mode = WAL;          -- survives power cuts far better on SD cards
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS beans  (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL,
  roaster TEXT, origin TEXT, process TEXT, roast_date TEXT, notes TEXT);
CREATE TABLE IF NOT EXISTS waters (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL,
  gh_ppm REAL, kh_ppm REAL, ca_ppm REAL, mg_ppm REAL, notes TEXT);
CREATE TABLE IF NOT EXISTS gear   (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL,
  kind TEXT CHECK (kind IN ('machine','grinder','brewer','filter','basket','other')), notes TEXT);

CREATE TABLE IF NOT EXISTS recipes (
  id INTEGER PRIMARY KEY, slug TEXT UNIQUE NOT NULL, name TEXT,
  method TEXT CHECK (method IN ('espresso','pourover','switch','aeropress','immersion')),
  brewer_id INT REFERENCES gear, grinder_id INT REFERENCES gear, water_id INT REFERENCES waters,
  dose_g REAL, water_g REAL, temp_c REAL, grind_setting TEXT,
  steps TEXT,        -- JSON [{"kind":"bloom|pour","at_s":0,"to_g":50}, {"kind":"end","at_s":180}]
  notes TEXT);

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
  rating INT, tds REAL, tasting_notes TEXT,
  detector_version INT,
  cloud_synced_at TEXT);                                 -- NULL until uploaded, and after any change

CREATE TABLE IF NOT EXISTS samples (
  brew_id INT REFERENCES brews ON DELETE CASCADE, t_ms INT, weight_g REAL, flow_gps REAL,
  PRIMARY KEY (brew_id, t_ms)) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS phases (
  brew_id INT REFERENCES brews ON DELETE CASCADE, seq INT, kind TEXT,
  start_ms INT, end_ms INT, water_g REAL, avg_flow_gps REAL,
  PRIMARY KEY (brew_id, seq));

CREATE INDEX IF NOT EXISTS brews_started ON brews (started_at);
"""

# a brew row with its recipe/bean/water/gear names joined in
BREW_SELECT = """
SELECT b.*, r.slug AS recipe, be.name AS bean, w.name AS water, g1.name AS grinder, g2.name AS brewer
FROM brews b LEFT JOIN recipes r ON r.id = b.recipe_id LEFT JOIN beans be ON be.id = b.bean_id
LEFT JOIN waters w ON w.id = b.water_id LEFT JOIN gear g1 ON g1.id = b.grinder_id
LEFT JOIN gear g2 ON g2.id = b.brewer_id
"""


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


# any change to a brew (an edit, a clean, a re-derive) means its cloud copy is out of date;
# phases/samples only change alongside a brews UPDATE, so watching brews is enough
SYNC_TRIGGER = """
CREATE TRIGGER IF NOT EXISTS brews_unsynced AFTER UPDATE ON brews
WHEN NEW.cloud_synced_at IS OLD.cloud_synced_at AND OLD.cloud_synced_at IS NOT NULL
BEGIN UPDATE brews SET cloud_synced_at = NULL WHERE id = NEW.id; END;
"""


def init() -> None:
    con = connect()
    con.executescript(SCHEMA)
    if "cloud_synced_at" not in {r["name"] for r in con.execute("PRAGMA table_info(brews)")}:
        con.execute("ALTER TABLE brews ADD COLUMN cloud_synced_at TEXT")   # databases from before it
    con.executescript(SYNC_TRIGGER)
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
    cols = ["name", *extra]
    cur = con.execute(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                      (name, *extra.values()))
    return cur.lastrowid
