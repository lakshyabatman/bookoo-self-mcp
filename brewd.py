"""brewd — one process on the Pi: Bookoo BLE recorder + SQLite + MCP server for Claude.

  BREWD_TOKEN=... python brewd.py                 # serve on 127.0.0.1:8765 (put Tailscale Funnel in front)
  python brewd.py --reprocess                     # re-run phase detection over every stored brew
"""
from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import os
import statistics
from datetime import datetime, timedelta, timezone
from typing import Literal

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

import bookoo_proto as bk
import db
import dialin
import extraction as ex
import phases as ph
import retention
import wrapped as wr
from scale import Scale

log = logging.getLogger("brewd")
TOKEN = os.environ.get("BREWD_TOKEN", "")
METHODS = ("espresso", "pourover", "switch", "aeropress", "immersion")
# 0 disables the nightly sweep. See retention.py for what it does and does not touch.
RETAIN_DAYS = int(os.environ.get("BREWD_RETENTION_DAYS", retention.RETAIN_DAYS))
SWEEP_EVERY_S = 24 * 3600
SWEEP_DELAY_S = 60          # let startup settle before the first sweep
CONTEXT_KEYS = ("bean", "water", "grinder", "brewer", "grind_setting", "dose_g", "water_temp_c", "notes")


def now() -> datetime:
    return datetime.now(timezone.utc)


def local(iso: str | None) -> str | None:
    return datetime.fromisoformat(iso).astimezone().strftime("%a %d %b %Y, %H:%M") if iso else None


# ---------------------------------------------------------------- saving a brew

def _apply_context(con, ctx: dict, recipe: dict | None) -> dict:
    """Merge recipe defaults with today's overrides into brew columns."""
    r = recipe or {}
    return {
        "bean_id": db.resolve(con, "beans", ctx.get("bean")),
        "water_id": db.resolve(con, "waters", ctx.get("water")) or r.get("water_id"),
        "grinder_id": db.resolve(con, "gear", ctx.get("grinder"), kind="grinder") or r.get("grinder_id"),
        "brewer_id": db.resolve(con, "gear", ctx.get("brewer"), kind="brewer") or r.get("brewer_id"),
        "grind_setting": ctx.get("grind_setting") or r.get("grind_setting"),
        "dose_g": ctx.get("dose_g") or r.get("dose_g"),
        "water_temp_c": ctx.get("water_temp_c") or r.get("temp_c"),
        "tasting_notes": ctx.get("notes"),
    }


def _store_derived(con, brew_id: int, samples: list, method: str, recipe: dict | None,
                   dose_g: float | None, derived: tuple[list[dict], dict] | None = None) -> dict:
    """Store phases/metrics for a curve. Pass `derived` — the (phases, metrics) pair from
    ph.derive() — when the caller already has it, so the segment analysis isn't run twice."""
    phases, metrics = derived if derived is not None else ph.analyze(samples, method)
    adh = ph.adherence(recipe, phases, metrics, dose_g)
    if n := len(ph.suspects(samples)):
        metrics["suspect_spikes"] = n          # so list_brews shows a brew worth cleaning
    con.execute("DELETE FROM phases WHERE brew_id = ?", (brew_id,))
    con.executemany(
        "INSERT INTO phases (brew_id, seq, kind, start_ms, end_ms, water_g, avg_flow_gps) "
        "VALUES (?,?,?,?,?,?,?)",
        [(brew_id, p["seq"], p["kind"], p["start_ms"], p["end_ms"], p["water_g"], p["avg_flow_gps"])
         for p in phases])
    # duration/final weight live here too, so excluding a spike corrects them on re-derive.
    con.execute("UPDATE brews SET metrics = ?, adherence = ?, detector_version = ?, "
                "duration_s = ?, final_weight_g = ? WHERE id = ?",
                (json.dumps(metrics), json.dumps(adh) if adh else None, ph.DETECTOR_VERSION,
                 samples[-1][0] if samples else None,
                 round(max(w for _, w, _ in samples[-20:]), 1) if samples else None, brew_id))
    return metrics


def save_brew(started_at: str, samples: list) -> int:
    with db.tx() as con:
        armed = db.row(con.execute("SELECT * FROM armed WHERE id = 1").fetchone())
        if armed and armed["expires_at"] < now().isoformat():
            armed = None
        con.execute("DELETE FROM armed")
        recipe = db.row(con.execute("SELECT * FROM recipes WHERE id = ?",
                                    (armed["recipe_id"],)).fetchone()) if armed and armed["recipe_id"] else None
        ctx = (armed or {}).get("context") or {}
        known = (ctx.get("method") or recipe["method"]) if (recipe or ctx.get("method")) else None
        source = "recipe" if known else "auto"
        method, phase_list, metrics = ph.derive(samples, known)
        cols = _apply_context(con, ctx, recipe)
        cur = con.execute(
            "INSERT OR IGNORE INTO brews (started_at, method, method_source, recipe_id, duration_s, "
            "final_weight_g, params, " + ", ".join(cols) + ") VALUES (?,?,?,?,?,?,?," +
            ",".join("?" * len(cols)) + ")",
            (started_at, method, source, recipe["id"] if recipe else None,
             samples[-1][0], round(max(w for _, w, _ in samples[-20:]), 1),
             json.dumps(p) if (p := {k: v for k, v in ctx.items() if k not in CONTEXT_KEYS}) else None,
             *cols.values()))
        brew_id = cur.lastrowid
        con.executemany("INSERT OR IGNORE INTO samples VALUES (?,?,?,?)",
                        [(brew_id, int(t * 1000), w, f) for t, w, f in samples])
        metrics = _store_derived(con, brew_id, samples, method, recipe, cols["dose_g"],
                                 (phase_list, metrics))
    log.info("saved brew %s (%s): %s", brew_id, method, metrics)
    return brew_id


MAX_EXCLUSIONS = 50        # a brew needs a handful at most; a huge list is a caller bug
MIN_KEPT_SAMPLES = 20      # refuse to hollow a brew out to nothing


def excluded_ranges(brew: dict | None) -> list[dict]:
    rs = ((brew or {}).get("params") or {}).get("excluded_ranges") or []
    return [r for r in rs if isinstance(r, dict) and "from_ms" in r and "to_ms" in r]


def _parse_ranges(ranges) -> tuple[list[dict], str | None]:
    """Validate caller-supplied exclusion windows. Returns (ranges, error) — these come from the
    model, so bad shapes are expected and must read back as an error, not a traceback."""
    if ranges is None:
        return [], None
    if not isinstance(ranges, list):
        return [], "ranges must be a list of {from_s, to_s}"
    out = []
    for r in ranges:
        if not isinstance(r, dict):
            return [], f"each range must be an object with from_s and to_s, got {type(r).__name__}"
        try:
            a, b = float(r["from_s"]), float(r["to_s"])
        except (KeyError, TypeError, ValueError):
            return [], "each range needs numeric from_s and to_s (seconds)"
        if b <= a:
            return [], f"to_s must be after from_s (got from_s={a}, to_s={b})"
        out.append({"from_ms": int(a * 1000), "to_ms": int(b * 1000),
                    "reason": str(r.get("reason") or "excluded by user")[:200]})
    return out, None


def _samples(con, brew_id: int, brew: dict | None = None) -> list:
    """Raw samples minus any ranges the user has excluded (a knocked scale, a swirl).

    Raw rows are never touched — exclusion lives in `brews.params`, so every derived number
    re-computes from the cleaned curve and the edit stays reversible.
    """
    if brew is None:
        brew = db.row(con.execute("SELECT params FROM brews WHERE id = ?", (brew_id,)).fetchone())
    drop = excluded_ranges(brew)
    return [[r["t_ms"] / 1000, r["weight_g"], r["flow_gps"]] for r in
            con.execute("SELECT * FROM samples WHERE brew_id = ? ORDER BY t_ms", (brew_id,))
            if not any(x["from_ms"] <= r["t_ms"] <= x["to_ms"] for x in drop)]


def reprocess(brew_id: int | None = None) -> int:
    with db.tx() as con:
        ids = [brew_id] if brew_id else [r["id"] for r in con.execute("SELECT id FROM brews")]
        for i in ids:
            b = db.row(con.execute("SELECT * FROM brews WHERE id = ?", (i,)).fetchone())
            recipe = db.row(con.execute("SELECT * FROM recipes WHERE id = ?",
                                        (b["recipe_id"],)).fetchone()) if b["recipe_id"] else None
            s = _samples(con, i, b)
            # an auto-detected method is derived too, so excluding a spike that fooled
            # classify() must be able to correct it. A method set by user/recipe stands.
            auto = b["method_source"] == "auto" and bool(s)
            method, phase_list, metrics = ph.derive(s, None if auto else b["method"])
            if auto and method != b["method"]:
                con.execute("UPDATE brews SET method = ? WHERE id = ?", (method, i))
            _store_derived(con, i, s, method, recipe, b["dose_g"], (phase_list, metrics))
    return len(ids)


# ---------------------------------------------------------------- read helpers

BREW_SELECT = """
SELECT b.*, r.slug AS recipe, be.name AS bean, w.name AS water, g1.name AS grinder, g2.name AS brewer
FROM brews b LEFT JOIN recipes r ON r.id = b.recipe_id LEFT JOIN beans be ON be.id = b.bean_id
LEFT JOIN waters w ON w.id = b.water_id LEFT JOIN gear g1 ON g1.id = b.grinder_id
LEFT JOIN gear g2 ON g2.id = b.brewer_id
"""


def brew_out(d: dict) -> dict:
    d = {k: v for k, v in d.items() if v is not None and not k.endswith("_id")}
    d["started_local"] = local(d.get("started_at"))
    out = d.get("metrics", {}).get("yield_g") or d.get("metrics", {}).get("total_water_g")
    if d.get("dose_g") and out:
        d["ratio"] = f"1:{out / d['dose_g']:.2f}"
    # Derived on read, not stored: the beverage-mass assumption can improve (or be replaced by a
    # weighed beverage_g) without needing a reprocess over every brew.
    if e := ex.extraction(d.get("method"), d.get("dose_g"), out, d.get("tds"), d.get("beverage_g")):
        d["extraction"] = e
    return d


# ---------------------------------------------------------------- MCP

scale = Scale(on_brew=lambda started, samples: asyncio.to_thread(save_brew, started, samples),
              address=os.environ.get("BREWD_SCALE_ADDRESS"))

mcp = MCPServer(
    "brewd",
    instructions=(
        "Coffee brew log for a Bookoo Themis scale attached to a Raspberry Pi. "
        "Workflow: when the user says they're about to brew, call arm_brew with the recipe and any "
        "bean/water/grind details — the next brew the scale records is tagged with it. Brews are "
        "captured automatically from timer start to stop. Weights in g, flow in g/s, times in s. "
        "Pour-over weight = water poured (drawdown end is when the user stops the timer). "
        "AeroPress press force shows as extra grams. Unknown beans/waters/gear named in any tool are "
        "created automatically. scale_setting changes the dose, beep, auto-off and flow smoothing; "
        "the scale's weight/flow/ratio mode cannot be changed over Bluetooth — the user must press "
        "the button on the scale. "
        "If the user gives a refractometer reading, record it with annotate_brew(tds=...) as a "
        "percentage — that plus the dose gives extraction yield, which appears under "
        "`extraction` on every brew and is the one number that says which way to move the grind. "
        "For a brewer sitting on the scale the beverage mass is estimated (water poured minus "
        "what the bed retains); if the user weighs the cup, pass beverage_g too and the estimate "
        "is replaced. When asked what to change next, call suggest_dial_in narrowed to one bean "
        "or recipe, and pass on its caveats — grind moves extraction, ratio moves strength."),
)


@mcp.tool()
async def scale_status() -> dict:
    """Live scale state (connected, weight, timer, battery) plus whatever brew is armed."""
    with db.tx() as con:
        armed = db.row(con.execute(
            "SELECT a.*, r.slug AS recipe FROM armed a LEFT JOIN recipes r ON r.id = a.recipe_id").fetchone())
    if armed and armed["expires_at"] < now().isoformat():
        armed = None
    return {**scale.status(), "armed": armed}


@mcp.tool()
async def arm_brew(recipe: str | None = None, method: str | None = None, bean: str | None = None,
                   water: str | None = None, grinder: str | None = None, brewer: str | None = None,
                   grind_setting: str | None = None, dose_g: float | None = None,
                   water_temp_c: float | None = None, notes: str | None = None,
                   start_timer: bool = False, expires_min: int = 20) -> dict:
    """Tag the NEXT brew. `recipe` is a recipe slug (see list_recipes); other fields override it for
    today. With start_timer=True the scale is reset, tared and its timer started immediately."""
    if method and method not in METHODS:
        return {"error": f"method must be one of {METHODS}"}
    with db.tx() as con:
        rid, recipe_dose = None, None
        if recipe:
            r = con.execute("SELECT id, dose_g FROM recipes WHERE slug = ? OR lower(name) = lower(?)",
                            (recipe, recipe)).fetchone()
            if not r:
                return {"error": f"no recipe '{recipe}'",
                        "recipes": [x["slug"] for x in con.execute("SELECT slug FROM recipes")]}
            rid, recipe_dose = r["id"], r["dose_g"]
        ctx = {k: v for k, v in dict(method=method, bean=bean, water=water, grinder=grinder,
                                       brewer=brewer, grind_setting=grind_setting, dose_g=dose_g,
                                       water_temp_c=water_temp_c, notes=notes).items() if v is not None}
        con.execute("INSERT OR REPLACE INTO armed VALUES (1, ?, ?, ?, ?)",
                    (rid, json.dumps(ctx), now().isoformat(),
                     (now() + timedelta(minutes=expires_min)).isoformat()))
    res = {"armed": True, "recipe": recipe, "context": ctx, "expires_in_min": expires_min,
           "scale": scale.status()}
    dose = dose_g if dose_g is not None else recipe_dose
    if dose:                                   # so the scale can show a ratio; harmless otherwise
        try:
            await scale.send(bk.set_dose(dose))
            res["dose_pushed"] = dose
        except RuntimeError as e:
            res["dose_pushed"] = str(e)
    if start_timer:
        try:
            await scale.send(bk.RESET_TIMER, bk.TARE_AND_START)
            res["timer"] = "started"
        except RuntimeError as e:
            res["timer"] = str(e)
    return res


@mcp.tool()
async def disarm() -> dict:
    """Cancel the armed brew."""
    with db.tx() as con:
        con.execute("DELETE FROM armed")
    return {"armed": False}


@mcp.tool()
async def scale_command(action: str) -> dict:
    """Control the scale: tare | start | stop | reset | tare_and_start (start needs a reset first)."""
    cmds = {"tare": [bk.TARE], "start": [bk.RESET_TIMER, bk.START_TIMER], "stop": [bk.STOP_TIMER],
            "reset": [bk.RESET_TIMER], "tare_and_start": [bk.RESET_TIMER, bk.TARE_AND_START]}
    if action not in cmds:
        return {"error": f"action must be one of {list(cmds)}"}
    try:
        await scale.send(*cmds[action])
    except RuntimeError as e:
        return {"error": str(e)}
    await asyncio.sleep(0.5)
    return {"ok": True, **scale.status()}


@mcp.tool()
async def scale_setting(dose_g: float | None = None, beep: int | None = None,
                        auto_off_min: int | None = None,
                        flow_smoothing: bool | None = None) -> dict:
    """Change scale settings; pass only what you want to change. dose_g (0.1-999.9) is the powder
    weight the scale uses to show a live ratio — set it when brewing in ratio mode. beep 0-5,
    auto_off_min 5-30 (raise it to stop the scale sleeping during a long prep).
    The working mode (weight / flow / ratio) CANNOT be set over Bluetooth — the scale has no
    command for it, so the user has to press the button. dose_g needs Ultra firmware V4.0.0+."""
    packets, applied = [], {}
    if dose_g is not None:
        packets.append(bk.set_dose(dose_g)); applied["dose_g"] = dose_g
    if beep is not None:
        packets.append(bk.set_beep(beep)); applied["beep"] = beep
    if auto_off_min is not None:
        packets.append(bk.set_auto_off(auto_off_min)); applied["auto_off_min"] = auto_off_min
    if flow_smoothing is not None:
        packets.append(bk.set_flow_smoothing(flow_smoothing)); applied["flow_smoothing"] = flow_smoothing
    if not packets:
        return {"error": "pass at least one of dose_g, beep, auto_off_min, flow_smoothing"}
    try:
        await scale.send(*packets)
    except RuntimeError as e:
        return {"error": str(e)}
    return {"ok": True, "applied": applied, **scale.status()}


@mcp.tool()
async def save_recipe(slug: str, method: str, name: str | None = None, dose_g: float | None = None,
                      water_g: float | None = None, temp_c: float | None = None,
                      grind_setting: str | None = None, brewer: str | None = None,
                      grinder: str | None = None, water: str | None = None,
                      steps: list[dict] | None = None, notes: str | None = None) -> dict:
    """Create or replace a recipe. water_g = total water (or espresso yield).
    steps: [{"kind":"bloom"|"pour","at_s":0,"to_g":50}, ..., {"kind":"end","at_s":180}]
    where to_g is the cumulative scale reading at the end of that pour."""
    if method not in METHODS:
        return {"error": f"method must be one of {METHODS}"}
    with db.tx() as con:
        con.execute(
            # created_at is deliberately absent from the UPDATE: editing a recipe must not reset
            # its age, or a recipe touched every fortnight would never be old enough to report.
            "INSERT INTO recipes (slug, name, method, brewer_id, grinder_id, water_id, dose_g, water_g, "
            "temp_c, grind_setting, steps, notes, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(slug) DO UPDATE SET name=excluded.name, method=excluded.method, "
            "brewer_id=excluded.brewer_id, grinder_id=excluded.grinder_id, water_id=excluded.water_id, "
            "dose_g=excluded.dose_g, water_g=excluded.water_g, temp_c=excluded.temp_c, "
            "grind_setting=excluded.grind_setting, steps=excluded.steps, notes=excluded.notes",
            (slug, name or slug, method, db.resolve(con, "gear", brewer, kind="brewer"),
             db.resolve(con, "gear", grinder, kind="grinder"), db.resolve(con, "waters", water),
             dose_g, water_g, temp_c, grind_setting, json.dumps(steps or []), notes, db.stamp()))
    return next(r for r in await list_recipes() if r["slug"] == slug)


@mcp.tool()
async def list_recipes() -> list[dict]:
    """All saved recipes with their steps."""
    with db.tx() as con:
        return [{k: v for k, v in db.row(r).items() if v is not None and not k.endswith("_id")}
                for r in con.execute(
                    "SELECT r.*, g1.name AS brewer, g2.name AS grinder, w.name AS water FROM recipes r "
                    "LEFT JOIN gear g1 ON g1.id = r.brewer_id LEFT JOIN gear g2 ON g2.id = r.grinder_id "
                    "LEFT JOIN waters w ON w.id = r.water_id ORDER BY slug")]


@mcp.tool()
async def save_library_item(kind: str, name: str, details: dict | None = None) -> dict:
    """Add/update a bean, water or piece of gear.
    kind='bean'  details: roaster, origin, process, roast_date, notes
    kind='water' details: gh_ppm, kh_ppm, ca_ppm, mg_ppm, notes
    kind='gear'  details: kind (machine|grinder|brewer|filter|basket|other), notes"""
    tables = {"bean": ("beans", {"roaster", "origin", "process", "roast_date", "notes"}),
              "water": ("waters", {"gh_ppm", "kh_ppm", "ca_ppm", "mg_ppm", "notes"}),
              "gear": ("gear", {"kind", "notes"})}
    if kind not in tables:
        return {"error": "kind must be bean | water | gear"}
    table, allowed = tables[kind]
    fields = {k: v for k, v in (details or {}).items() if k in allowed}
    with db.tx() as con:
        i = db.resolve(con, table, name)
        if fields:
            con.execute(f"UPDATE {table} SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                        (*fields.values(), i))
        return dict(con.execute(f"SELECT * FROM {table} WHERE id = ?", (i,)).fetchone())


@mcp.tool()
async def list_library() -> dict:
    """All beans, waters and gear."""
    with db.tx() as con:
        return {t: [dict(r) for r in con.execute(f"SELECT * FROM {t} ORDER BY name")]
                for t in ("beans", "waters", "gear")}


@mcp.tool()
async def list_brews(limit: int = 15, since: str | None = None, method: str | None = None,
                     bean: str | None = None, recipe: str | None = None) -> list[dict]:
    """Recent brews, newest first, with metrics. `since` is an ISO date."""
    q, a = BREW_SELECT + " WHERE 1=1", []
    for cond, val in (("b.started_at >= ?", since), ("b.method = ?", method),
                      ("lower(be.name) LIKE lower(?)", f"%{bean}%" if bean else None),
                      ("r.slug = ?", recipe)):
        if val:
            q += f" AND {cond}"; a.append(val)
    q += " ORDER BY b.started_at DESC LIMIT ?"; a.append(limit)
    with db.tx() as con:
        rows = [brew_out(db.row(r)) for r in con.execute(q, a)]
    for r in rows:
        r.pop("adherence", None)
    return rows


@mcp.tool()
async def get_brew(brew_id: int | None = None, curve_points: int = 30) -> dict:
    """One brew in full: metrics, phases, recipe adherence and a downsampled weight curve.
    Omit brew_id for the latest brew."""
    with db.tx() as con:
        r = con.execute(BREW_SELECT + (" WHERE b.id = ?" if brew_id else " ORDER BY b.started_at DESC LIMIT 1"),
                        (brew_id,) if brew_id else ()).fetchone()
        if not r:
            return {"error": "no such brew"}
        d = brew_out(db.row(r))
        d["phases"] = [{k: p[k] for k in ("kind", "start_ms", "end_ms", "water_g", "avg_flow_gps")}
                       for p in con.execute("SELECT * FROM phases WHERE brew_id = ? ORDER BY seq", (r["id"],))]
        s = _samples(con, r["id"], d)
        if sus := ph.suspects(s):
            d["suspects"] = sus            # offer clean_brew; nothing is changed until asked
        if excl := excluded_ranges(d):
            d["excluded_ranges"] = excl
        if curve_points > 0:
            step = max(1, len(s) // curve_points)
            d["curve"] = [[round(t, 1), w, f] for t, w, f in s[::step]]
            d["curve_columns"] = ["t_s", "weight_g", "flow_gps"]
    return d


@mcp.tool()
async def clean_brew(brew_id: int | None = None, ranges: list[dict] | None = None,
                     auto: bool = False, undo: bool = False) -> dict:
    """Drop artefact samples from a brew curve — a knocked scale or a swirled brewer leaves a spike
    that skews the metrics and can even make the method detect wrong. `auto=True` excludes
    everything get_brew reported under "suspects"; `ranges` takes explicit [{"from_s":..,"to_s":..}]
    windows; `undo=True` restores everything previously excluded. Raw samples are never deleted, so
    this is always reversible, and phases/metrics are re-derived straight after."""
    if undo and (ranges or auto):
        return {"error": "undo=True clears every exclusion; don't combine it with ranges or auto"}
    new, bad = _parse_ranges(ranges)
    if bad:
        return {"error": bad}
    with db.tx() as con:
        row = con.execute("SELECT * FROM brews WHERE id = ?" if brew_id else
                          "SELECT * FROM brews ORDER BY started_at DESC LIMIT 1",
                          (brew_id,) if brew_id else ()).fetchone()
        if not row:
            return {"error": "no such brew"}
        brew = db.row(row)
        brew_id = brew["id"]
        before = brew.get("metrics") or {}
        found = ph.suspects(_samples(con, brew_id, brew))
        keep = [] if undo else excluded_ranges(brew) + new + (found if auto else [])
        keep = list({(r["from_ms"], r["to_ms"]): r for r in keep}.values())   # drop repeats
        if not undo and not keep:
            return {"error": "nothing to exclude — pass ranges=[{from_s,to_s}] or auto=True",
                    "suspects": found}
        if len(keep) > MAX_EXCLUSIONS:
            return {"error": f"too many exclusions ({len(keep)}); max {MAX_EXCLUSIONS}"}
        if len(_samples(con, brew_id, {"params": {"excluded_ranges": keep}})) < MIN_KEPT_SAMPLES:
            return {"error": "that would exclude almost the whole brew — delete_brew it instead",
                    "samples_that_would_remain":
                        len(_samples(con, brew_id, {"params": {"excluded_ranges": keep}}))}
        params = {k: v for k, v in (brew.get("params") or {}).items() if k != "excluded_ranges"}
        if keep:
            params["excluded_ranges"] = keep
        con.execute("UPDATE brews SET params = ? WHERE id = ?",
                    (json.dumps(params) if params else None, brew_id))
    reprocess(brew_id)
    after = await get_brew(brew_id, curve_points=0)
    with db.tx() as con:
        raw = con.execute("SELECT count(*) c FROM samples WHERE brew_id = ?", (brew_id,)).fetchone()["c"]
        kept = len(_samples(con, brew_id))
    return {"brew_id": brew_id, "excluded_ranges": keep, "samples_dropped": raw - kept,
            "samples_kept": kept, "metrics_before": before, "metrics_after": after.get("metrics"),
            "method_before": brew.get("method"), "method_now": after.get("method")}


@mcp.tool()
async def delete_brew(brew_id: int) -> dict:
    """Permanently delete one brew and its samples. This CANNOT be undone, so only call it for a
    brew the user has actually asked to remove (a mistrigger, a test, a duplicate) — and confirm
    first if they're asking for several at once. brew_id is required: there is deliberately no
    way to delete everything in one call."""
    with db.tx() as con:
        brew = db.row(con.execute(BREW_SELECT + " WHERE b.id = ?", (brew_id,)).fetchone())
        if not brew:
            return {"error": f"no brew {brew_id}"}
        n = con.execute("SELECT count(*) c FROM samples WHERE brew_id = ?", (brew_id,)).fetchone()["c"]
        con.execute("DELETE FROM brews WHERE id = ?", (brew_id,))      # samples/phases cascade
    log.info("deleted brew %s (%s)", brew_id, brew.get("started_at"))
    return {"deleted": True, "brew_id": brew_id, "started_local": local(brew.get("started_at")),
            "method": brew.get("method"), "final_weight_g": brew.get("final_weight_g"),
            "samples_removed": n, "undo": "not possible — the samples are gone"}


@mcp.tool()
async def annotate_brew(brew_id: int | None = None, method: str | None = None, recipe: str | None = None,
                        bean: str | None = None, water: str | None = None, grinder: str | None = None,
                        brewer: str | None = None, grind_setting: str | None = None,
                        dose_g: float | None = None, water_temp_c: float | None = None,
                        rating: int | None = None, tds: float | None = None,
                        beverage_g: float | None = None,
                        tasting_notes: str | None = None) -> dict:
    """Fill in or correct details on a brew (latest if brew_id omitted). Changing method or recipe
    re-runs phase detection.

    tds is the refractometer reading as a PERCENTAGE (filter ~1.2-1.45, espresso ~7-12). With a
    dose it yields extraction yield, which is the number that actually tells you which way to
    move the grind. beverage_g is the drink weighed in the cup — only worth recording for a
    brewer that sits on the scale (V60, Switch, AeroPress), where the logged weight is water
    poured and some of it stays in the bed; given it, EY stops being an estimate."""
    if method and method not in METHODS:
        return {"error": f"method must be one of {METHODS}"}
    with db.tx() as con:
        if not brew_id:
            brew_id = con.execute("SELECT id FROM brews ORDER BY started_at DESC LIMIT 1").fetchone()["id"]
        sets: dict = {k: v for k, v in dict(grind_setting=grind_setting, dose_g=dose_g,
                                             water_temp_c=water_temp_c, rating=rating, tds=tds,
                                             beverage_g=beverage_g,
                                             tasting_notes=tasting_notes).items() if v is not None}
        if method:
            sets.update(method=method, method_source="user")
        if recipe:
            rr = con.execute("SELECT id FROM recipes WHERE slug = ?", (recipe,)).fetchone()
            if not rr:
                return {"error": f"no recipe '{recipe}'"}
            sets["recipe_id"] = rr["id"]
        for col, table, name, extra in (("bean_id", "beans", bean, {}), ("water_id", "waters", water, {}),
                                        ("grinder_id", "gear", grinder, {"kind": "grinder"}),
                                        ("brewer_id", "gear", brewer, {"kind": "brewer"})):
            if name:
                sets[col] = db.resolve(con, table, name, **extra)
        if sets:
            con.execute(f"UPDATE brews SET {', '.join(f'{k} = ?' for k in sets)} WHERE id = ?",
                        (*sets.values(), brew_id))
    if method or recipe or dose_g:
        reprocess(brew_id)
    return await get_brew(brew_id, curve_points=0)


@mcp.tool()
async def brew_stats(days: int = 30, method: str | None = None, recipe: str | None = None) -> dict:
    """Averages over the last N days and the best-rated brews."""
    since = (now() - timedelta(days=days)).isoformat()
    rows = await list_brews(limit=100_000, since=since, method=method, recipe=recipe)
    if not rows:
        return {"count": 0}
    keys = sorted({k for r in rows for k in r.get("metrics", {})})
    avg = {k: round(statistics.mean(v), 2) for k in keys
           if (v := [r["metrics"][k] for r in rows if isinstance(r.get("metrics", {}).get(k), (int, float))])}
    top = sorted((r for r in rows if r.get("rating")), key=lambda r: -r["rating"])[:5]
    out = {"count": len(rows), "by_method": {m: sum(r["method"] == m for r in rows)
                                             for m in {r["method"] for r in rows}},
           "avg_metrics": avg,
           "top_rated": [{k: r.get(k) for k in ("id", "started_local", "method", "recipe", "bean",
                                                "water", "grind_setting", "rating", "ratio",
                                                "tasting_notes")}
                         for r in top]}
    measured = [r for r in rows if (r.get("extraction") or {}).get("ey_pct")]
    if measured:
        es = [r["extraction"] for r in measured]
        bands = [e["ey_band"] for e in es]
        out["extraction"] = {
            "measured_brews": len(es),
            "avg_ey_pct": round(statistics.mean(e["ey_pct"] for e in es), 2),
            "avg_tds_pct": round(statistics.mean(e["tds_pct"] for e in es), 3),
            "ey_target_pct": list(ex.EY_TARGET),
            "ey_bands": {b: bands.count(b) for b in sorted(set(bands))},
            # closest to the middle of the 18-22% window, i.e. the most textbook extraction
            "closest_to_target": min(
                ({"id": r["id"], "ey_pct": r["extraction"]["ey_pct"], "rating": r.get("rating"),
                  "grind_setting": r.get("grind_setting")} for r in measured),
                key=lambda r: abs(r["ey_pct"] - sum(ex.EY_TARGET) / 2)),
        }
    rated_unmeasured = len(rows) - len(measured)
    if rated_unmeasured:
        out["note"] = (f"{rated_unmeasured} of {len(rows)} brews have no TDS, so they contribute "
                       f"nothing to extraction yield — log tds to make these averages mean more")
    return out


@mcp.tool()
async def suggest_dial_in(bean: str | None = None, recipe: str | None = None,
                          method: str | None = None, days: int = 90, limit: int = 20) -> dict:
    """What to change on the next brew, from what's already logged. Narrow it to one bean and/or
    recipe — advice across different coffees is meaningless.

    Returns ranked `suggestions`, each with the brews it came from and a confidence. Strongest
    signal is measured extraction yield (needs `tds` on the brews); failing that it reads the
    tasting-note vocabulary, the ratings against the grind, and the timings. `varied` lists what
    else moved across those brews, and `caveat` appears when more than one thing changed, because
    then it isn't a controlled comparison. `to_sharpen_this` says what to start recording.

    Grind and ratio are kept separate on purpose: grind/time move extraction yield, ratio moves
    strength. Report the suggestions as suggestions — nothing here is measured truth unless the
    brews carry TDS."""
    if method and method not in METHODS:
        return {"error": f"method must be one of {METHODS}"}
    since = (now() - timedelta(days=days)).isoformat()
    rows = await list_brews(limit=limit, since=since, method=method, bean=bean, recipe=recipe)
    out = dialin.suggest(rows, method or (rows[0].get("method") if rows else None))
    out["filter"] = {k: v for k, v in dict(bean=bean, recipe=recipe, method=method,
                                           days=days).items() if v is not None}
    return out


def _rederive(ids: list[int]) -> list[int]:
    """Re-derive each brew; return the ids that failed. One bad curve must not sink the rest."""
    failed = []
    for i in ids:
        try:
            reprocess(i)
        except Exception:  # noqa: BLE001
            log.exception("re-deriving brew %s failed", i)
            failed.append(i)
    return failed


@mcp.tool()
async def brew_wrapped(period: Literal["1m", "3m", "1y"] = "1m") -> dict:
    """Brew Wrapped for the last month (1m), 3 months (3m) or year (1y): volume, streaks, habits,
    favourite methods/recipes/beans/gear and the best-rated brew.

    Brews are validated first. Ones whose metrics predate the current detector are re-derived
    (listed under validation.reprocessed). Ones that fail to re-derive, or have no curve, nothing
    on the scale or uncleaned spikes, are left out and listed under validation.excluded — offer
    clean_brew for spikes. `coverage` counts the brews carrying a dose, rating, TDS or a usable
    extraction yield: say so when a figure rests on few."""
    end = now()
    window = ((end - timedelta(days=wr.PERIODS[period])).isoformat(), end.isoformat())
    in_window = " WHERE b.started_at BETWEEN ? AND ?"
    with db.tx() as con:
        stale = [r["id"] for r in con.execute(
            "SELECT id FROM brews b" + in_window + " AND detector_version IS NOT ? "
            "AND EXISTS (SELECT 1 FROM samples s WHERE s.brew_id = b.id)", (*window, ph.DETECTOR_VERSION))]
    # off the event loop: after a detector bump this is a year of curves, and the loop also
    # carries the live BLE stream
    failed = set(await asyncio.to_thread(_rederive, stale))
    with db.tx() as con:
        # peak of the kept curve (user-excluded ranges skipped, as _samples() does); a brew
        # with no samples has no row here
        peaks = {r["id"]: r["peak"] for r in con.execute(
            "SELECT b.id, MAX(s.weight_g) AS peak FROM brews b JOIN samples s ON s.brew_id = b.id"
            + in_window + " AND NOT EXISTS (SELECT 1 FROM json_each(b.params, '$.excluded_ranges') x "
            "WHERE s.t_ms BETWEEN json_extract(x.value, '$.from_ms') AND json_extract(x.value, '$.to_ms')) "
            "GROUP BY b.id", window)}
        rows = [brew_out(db.row(r)) for r in con.execute(BREW_SELECT + in_window, window)]
    out = {"period": period, "from_local": local(window[0]), "to_local": local(window[1]),
           **wr.summarize(rows, peaks, failed)}
    out["validation"]["reprocessed"] = [i for i in stale if i not in failed]
    return out


def _references(con, col: str, rid: int) -> dict:
    """How many brews/recipes point at a library row, so a delete can be honest about it."""
    counts = {}
    for table in ("brews", "recipes"):
        cols = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
        if col in cols:
            n = con.execute(f"SELECT count(*) c FROM {table} WHERE {col} = ?", (rid,)).fetchone()["c"]
            if n:
                counts[table] = n
    return counts


@mcp.tool()
async def delete_recipe(slug: str, force: bool = False) -> dict:
    """Delete a recipe. Brews that used it are KEPT — they just stop being linked, and their
    recipe adherence is dropped. If any brew references it the call refuses until force=True,
    so the user can be told what they're about to unlink first."""
    with db.tx() as con:
        r = con.execute("SELECT * FROM recipes WHERE slug = ?", (slug,)).fetchone()
        if not r:
            return {"error": f"no recipe '{slug}'",
                    "recipes": [x["slug"] for x in con.execute("SELECT slug FROM recipes")]}
        used = con.execute("SELECT count(*) c FROM brews WHERE recipe_id = ?", (r["id"],)).fetchone()["c"]
        if used and not force:
            return {"error": f"{used} brew(s) use '{slug}'. Deleting it unlinks them and clears "
                             f"their adherence, but keeps the brews. Pass force=True to go ahead.",
                    "brews_affected": used}
        ids = [x["id"] for x in con.execute("SELECT id FROM brews WHERE recipe_id = ?", (r["id"],))]
        con.execute("UPDATE brews SET recipe_id = NULL, adherence = NULL WHERE recipe_id = ?", (r["id"],))
        con.execute("DELETE FROM armed WHERE recipe_id = ?", (r["id"],))
        con.execute("DELETE FROM recipes WHERE id = ?", (r["id"],))
    log.info("deleted recipe %s (unlinked %s brews)", slug, len(ids))
    return {"deleted": True, "recipe": slug, "brews_unlinked": ids}


@mcp.tool()
async def delete_library_item(kind: str, name: str, force: bool = False) -> dict:
    """Delete a bean, water or piece of gear. kind = bean | water | gear. Brews and recipes that
    reference it are KEPT and simply lose that field; the call refuses until force=True if
    anything references it. Useful for clearing out typos — note that any tool naming an unknown
    bean/water/gear creates it, so the library picks up misspellings."""
    spec = {"bean": ("beans", ["bean_id"]), "water": ("waters", ["water_id"]),
            "gear": ("gear", ["grinder_id", "brewer_id"])}
    if kind not in spec:
        return {"error": "kind must be bean | water | gear"}
    table, cols = spec[kind]
    with db.tx() as con:
        r = con.execute(f"SELECT * FROM {table} WHERE lower(name) = lower(?)", (name,)).fetchone()
        if not r:
            return {"error": f"no {kind} '{name}'",
                    kind: [x["name"] for x in con.execute(f"SELECT name FROM {table} ORDER BY name")]}
        refs = {c: _references(con, c, r["id"]) for c in cols}
        refs = {c: v for c, v in refs.items() if v}
        if refs and not force:
            return {"error": f"'{r['name']}' is still referenced. Deleting it clears that field on "
                             f"those rows but keeps them. Pass force=True to go ahead.",
                    "references": refs}
        for c in cols:
            for t in ("brews", "recipes"):
                have = {x["name"] for x in con.execute(f"PRAGMA table_info({t})")}
                if c in have:
                    con.execute(f"UPDATE {t} SET {c} = NULL WHERE {c} = ?", (r["id"],))
        con.execute(f"DELETE FROM {table} WHERE id = ?", (r["id"],))
    log.info("deleted %s %s", kind, r["name"])
    return {"deleted": True, "kind": kind, "name": r["name"], "references_cleared": refs}


@mcp.tool()
async def cleanup_storage(days: int = RETAIN_DAYS, apply: bool = False) -> dict:
    """Remove stored rows that belong to no brew. Defaults to a PREVIEW — call it with
    apply=True to actually delete, and show the user the preview first.

    Naming an unknown bean/water/gear in any tool creates it, so the library collects typos and
    coffees that never got brewed. This sweeps library rows that are older than `days`, hold
    nothing but a name, and are referenced by no brew or recipe — plus an expired armed slot and
    any sample/phase whose brew is gone. It runs on its own once a day; this tool is for running
    it now or seeing what it would take.

    Recipes, and library rows with details somebody typed (a roaster, water chemistry, notes),
    are NEVER swept — they come back under `needs_a_decision` for the user to confirm, then go
    via delete_recipe / delete_library_item. No brew is ever touched."""
    if days < 1:
        return {"error": "days must be at least 1 (pass BREWD_RETENTION_DAYS=0 in the service "
                         "environment to turn the automatic sweep off instead)"}
    with db.tx() as con:
        return retention.sweep(con, days, apply=apply)


async def sweep_loop(days: int) -> None:
    """The cron. brewd is already a long-running process, so this is a task rather than a crontab
    entry — one service to install, and nothing to go stale if the code moves."""
    await asyncio.sleep(SWEEP_DELAY_S)
    while True:
        try:
            with db.tx() as con:
                r = retention.sweep(con, days, apply=True)
            if r["total"]:
                log.info("retention sweep removed %s: %s", r["total"], r["swept"])
            if d := r.get("needs_a_decision"):
                log.info("retention: %s left for the user to decide on", {k: len(v) for k, v in d.items()})
        except Exception:  # noqa: BLE001
            log.exception("retention sweep failed")      # never take the server down with it
        await asyncio.sleep(SWEEP_EVERY_S)


@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request) -> JSONResponse:
    return JSONResponse({"ok": True, "scale_connected": scale.connected})


class BearerAuth:
    """Everything except /health needs `Authorization: Bearer $BREWD_TOKEN`."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        open_path = scope.get("path", "") == "/health" or scope.get("path", "").startswith("/.well-known/")
        if scope["type"] == "http" and not open_path:
            auth = dict(scope["headers"]).get(b"authorization", b"").decode()
            if not TOKEN or not hmac.compare_digest(auth, f"Bearer {TOKEN}"):
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


async def main(host: str, port: int, with_scale: bool) -> None:
    db.init()
    # MCP's DNS-rebinding guard only accepts Host headers it knows; add the Funnel hostname.
    public = os.environ.get("BREWD_PUBLIC_HOST", "")          # e.g. mypi.tail1234.ts.net
    hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"] + ([public, f"{public}:*"] if public else [])
    origins = (["http://127.0.0.1:*", "http://localhost:*", "https://claude.ai", "https://claude.com"]
               + ([f"https://{public}"] if public else []))
    security = TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                         allowed_hosts=hosts, allowed_origins=origins)
    app = BearerAuth(mcp.streamable_http_app(host=host, transport_security=security))
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="info"))
    tasks = [server.serve()] + ([scale.run()] if with_scale else [])
    if RETAIN_DAYS > 0:
        tasks.append(sweep_loop(RETAIN_DAYS))
    log.info("brewd listening on %s:%s (scale %s, retention %s)", host, port,
             "on" if with_scale else "off",
             f"{RETAIN_DAYS}d" if RETAIN_DAYS > 0 else "off")
    await asyncio.gather(*tasks)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-scale", action="store_true", help="run without Bluetooth (testing)")
    ap.add_argument("--reprocess", action="store_true", help="re-run phase detection on all brews")
    ap.add_argument("--cleanup", action="store_true",
                    help="preview the retention sweep (rows belonging to no brew) and exit")
    ap.add_argument("--apply", action="store_true", help="with --cleanup: actually delete")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    if a.reprocess:
        db.init(); print(f"reprocessed {reprocess()} brews")
    elif a.cleanup:
        db.init()
        with db.tx() as con:
            print(json.dumps(retention.sweep(con, max(1, RETAIN_DAYS), apply=a.apply), indent=2))
    else:
        if not TOKEN:
            raise SystemExit("set BREWD_TOKEN first (e.g. export BREWD_TOKEN=$(openssl rand -hex 24))")
        asyncio.run(main(a.host, a.port, not a.no_scale))
