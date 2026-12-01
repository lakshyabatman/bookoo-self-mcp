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

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

import bookoo_proto as bk
import db
import phases as ph
from scale import Scale

log = logging.getLogger("brewd")
TOKEN = os.environ.get("BREWD_TOKEN", "")
METHODS = ("espresso", "pourover", "switch", "aeropress", "immersion")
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
                   dose_g: float | None) -> dict:
    phases, metrics = ph.analyze(samples, method)
    adh = ph.adherence(recipe, phases, metrics, dose_g)
    con.execute("DELETE FROM phases WHERE brew_id = ?", (brew_id,))
    con.executemany(
        "INSERT INTO phases (brew_id, seq, kind, start_ms, end_ms, water_g, avg_flow_gps) "
        "VALUES (?,?,?,?,?,?,?)",
        [(brew_id, p["seq"], p["kind"], p["start_ms"], p["end_ms"], p["water_g"], p["avg_flow_gps"])
         for p in phases])
    con.execute("UPDATE brews SET metrics = ?, adherence = ?, detector_version = ? WHERE id = ?",
                (json.dumps(metrics), json.dumps(adh) if adh else None, ph.DETECTOR_VERSION, brew_id))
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
        if recipe or ctx.get("method"):
            method, source = ctx.get("method") or recipe["method"], "recipe"
        else:
            method, source = ph.classify(samples), "auto"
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
        metrics = _store_derived(con, brew_id, samples, method, recipe, cols["dose_g"])
    log.info("saved brew %s (%s): %s", brew_id, method, metrics)
    return brew_id


def _samples(con, brew_id: int) -> list:
    return [[r["t_ms"] / 1000, r["weight_g"], r["flow_gps"]] for r in
            con.execute("SELECT * FROM samples WHERE brew_id = ? ORDER BY t_ms", (brew_id,))]


def reprocess(brew_id: int | None = None) -> int:
    with db.tx() as con:
        ids = [brew_id] if brew_id else [r["id"] for r in con.execute("SELECT id FROM brews")]
        for i in ids:
            b = db.row(con.execute("SELECT * FROM brews WHERE id = ?", (i,)).fetchone())
            recipe = db.row(con.execute("SELECT * FROM recipes WHERE id = ?",
                                        (b["recipe_id"],)).fetchone()) if b["recipe_id"] else None
            _store_derived(con, i, _samples(con, i), b["method"], recipe, b["dose_g"])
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
        "the button on the scale."),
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
            "INSERT INTO recipes (slug, name, method, brewer_id, grinder_id, water_id, dose_g, water_g, "
            "temp_c, grind_setting, steps, notes) VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(slug) DO UPDATE SET name=excluded.name, method=excluded.method, "
            "brewer_id=excluded.brewer_id, grinder_id=excluded.grinder_id, water_id=excluded.water_id, "
            "dose_g=excluded.dose_g, water_g=excluded.water_g, temp_c=excluded.temp_c, "
            "grind_setting=excluded.grind_setting, steps=excluded.steps, notes=excluded.notes",
            (slug, name or slug, method, db.resolve(con, "gear", brewer, kind="brewer"),
             db.resolve(con, "gear", grinder, kind="grinder"), db.resolve(con, "waters", water),
             dose_g, water_g, temp_c, grind_setting, json.dumps(steps or []), notes))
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
        if curve_points > 0:
            s = _samples(con, r["id"])
            step = max(1, len(s) // curve_points)
            d["curve"] = [[round(t, 1), w, f] for t, w, f in s[::step]]
            d["curve_columns"] = ["t_s", "weight_g", "flow_gps"]
    return d


@mcp.tool()
async def annotate_brew(brew_id: int | None = None, method: str | None = None, recipe: str | None = None,
                        bean: str | None = None, water: str | None = None, grinder: str | None = None,
                        brewer: str | None = None, grind_setting: str | None = None,
                        dose_g: float | None = None, water_temp_c: float | None = None,
                        rating: int | None = None, tds: float | None = None,
                        tasting_notes: str | None = None) -> dict:
    """Fill in or correct details on a brew (latest if brew_id omitted). Changing method or recipe
    re-runs phase detection."""
    if method and method not in METHODS:
        return {"error": f"method must be one of {METHODS}"}
    with db.tx() as con:
        if not brew_id:
            brew_id = con.execute("SELECT id FROM brews ORDER BY started_at DESC LIMIT 1").fetchone()["id"]
        sets: dict = {k: v for k, v in dict(grind_setting=grind_setting, dose_g=dose_g,
                                             water_temp_c=water_temp_c, rating=rating, tds=tds,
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
    return {"count": len(rows), "by_method": {m: sum(r["method"] == m for r in rows)
                                              for m in {r["method"] for r in rows}},
            "avg_metrics": avg,
            "top_rated": [{k: r.get(k) for k in ("id", "started_local", "method", "recipe", "bean",
                                                   "water", "grind_setting", "rating", "ratio", "tasting_notes")}
                          for r in top]}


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
    log.info("brewd listening on %s:%s (scale %s)", host, port, "on" if with_scale else "off")
    await asyncio.gather(*tasks)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-scale", action="store_true", help="run without Bluetooth (testing)")
    ap.add_argument("--reprocess", action="store_true", help="re-run phase detection on all brews")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    if a.reprocess:
        db.init(); print(f"reprocessed {reprocess()} brews")
    else:
        if not TOKEN:
            raise SystemExit("set BREWD_TOKEN first (e.g. export BREWD_TOKEN=$(openssl rand -hex 24))")
        asyncio.run(main(a.host, a.port, not a.no_scale))
