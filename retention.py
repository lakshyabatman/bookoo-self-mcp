"""Retention sweep: drop stored rows that no brew points at any more.

brewd creates library rows on sight. `db.resolve()` inserts any bean/water/gear named in any
tool call, which is what makes *"arm the V60 with the Kenya Kiambu"* work with no setup step —
and also means every typo, every one-off and every coffee that never got brewed becomes a
permanent row. Nothing references those rows, nothing ever will, and they pile up in
`list_library`, which is exactly the context Claude reads before answering a question.

Swept once a row is older than `days` (default 15):

  * **bare orphan library rows** — a name and nothing else, which is precisely what `resolve()`
    creates, and which no brew or recipe references. `kind` on gear does not count as detail:
    `resolve()` fills it in itself. Gear is only swept when its kind is one a column can point at
    (grinder, brewer) — see REFERENCEABLE_GEAR_KINDS.
  * **an expired `armed` slot** — the "next brew is..." row is cleared when a brew lands, but if
    no brew ever lands it sits there past its own expiry indefinitely. Swept on its own
    `expires_at` rather than the retention window: that TTL is the user's.
  * **samples and phases whose brew is gone** — these cascade on delete so there should never be
    any; it is belt and braces for a row that slipped through a connection without
    `foreign_keys = ON`. The one case that ignores `days`, because an orphan sample is
    unreachable at any age.

NOT swept, only reported under `needs_a_decision`:

  * **recipes**, and **library rows carrying detail somebody typed** — a roaster, a water's
    mineral content, notes. A water profile that was actually measured is not clutter, and
    deleting it on a timer would be a data loss nobody asked for. They come back as candidates
    so Claude can offer `delete_recipe` / `delete_library_item` instead.

No brew, and no sample, phase or metric belonging to a brew, is ever touched: everything swept
here is either unreferenced or unreachable. A row whose `created_at` is NULL is never swept —
its age is unknown, and the migration dates every pre-existing row, so NULL means something
unexpected happened and guessing would be the wrong move.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

RETAIN_DAYS = 15

# table -> (columns that reference it, columns that only a human fills in)
LIBRARY = {
    "beans": ((("brews", "bean_id"),),
              ("roaster", "origin", "process", "roast_date", "notes")),
    "waters": ((("brews", "water_id"), ("recipes", "water_id")),
               ("gh_ppm", "kh_ppm", "ca_ppm", "mg_ppm", "notes")),
    "gear": ((("brews", "grinder_id"), ("brews", "brewer_id"),
              ("recipes", "grinder_id"), ("recipes", "brewer_id")),
             ("notes",)),            # `kind` is set by resolve(), so it is not user detail
}

# Gear kinds that some column can actually point at. A machine, filter, basket or `other` is
# referenced by NO column in brews or recipes — the schema has only grinder_id and brewer_id — so
# such a row is unreferenced BY CONSTRUCTION and would look like clutter for ever. An espresso
# machine is not clutter. Those kinds are reported, never swept. A NULL kind is treated the same
# way: resolve() always sets grinder/brewer when it auto-creates, so a blank kind means somebody
# added that row deliberately with save_library_item.
REFERENCEABLE_GEAR_KINDS = ("grinder", "brewer")


def _unreferenced(refs) -> str:
    """SQL fragment: this row is pointed at by nothing."""
    return " AND ".join(f"id NOT IN (SELECT {col} FROM {t} WHERE {col} IS NOT NULL)"
                        for t, col in refs)


def _orphans(con, table: str, cutoff: str) -> tuple[list[dict], list[dict]]:
    """(bare, detailed) orphan rows older than the cutoff, each as {id, name, created_at}."""
    refs, detail = LIBRARY[table]
    rows = con.execute(
        f"SELECT * FROM {table} WHERE created_at IS NOT NULL AND created_at < ? "
        f"AND {_unreferenced(refs)} ORDER BY name", (cutoff,)).fetchall()
    bare, detailed = [], []
    for r in rows:
        d = dict(r)
        extra = {k: d[k] for k in detail if d.get(k) not in (None, "")}
        out = {"id": d["id"], "name": d["name"], "created_at": d["created_at"]}
        if table == "gear" and (d.get("kind") or "") not in REFERENCEABLE_GEAR_KINDS:
            detailed.append({**out, "detail": {"kind": d.get("kind")},
                             "why_kept": "nothing in brews or recipes can reference a "
                                         f"{d.get('kind') or 'kind-less'} row, so it can never "
                                         "stop looking unreferenced"})
        elif extra:
            detailed.append({**out, "detail": extra})
        else:
            bare.append(out)
    return bare, detailed


def sweep(con, days: int = RETAIN_DAYS, apply: bool = False, now: datetime | None = None) -> dict:
    """Find (and with apply=True remove) stored rows unrelated to any brew. See module docstring."""
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=days)).isoformat(timespec="seconds")

    sweepable: dict = {}
    decide: dict = {}
    for table in LIBRARY:
        bare, detailed = _orphans(con, table, cutoff)
        if bare:
            sweepable[table] = bare
        if detailed:
            decide[table] = detailed

    # Recipes are deliberate creations, so they are never swept — just surfaced.
    orphan_recipes = [dict(r) for r in con.execute(
        "SELECT id, slug, name, created_at FROM recipes WHERE created_at IS NOT NULL "
        "AND created_at < ? AND id NOT IN (SELECT recipe_id FROM brews WHERE recipe_id IS NOT NULL) "
        "AND id NOT IN (SELECT recipe_id FROM armed WHERE recipe_id IS NOT NULL) ORDER BY slug",
        (cutoff,))]
    if orphan_recipes:
        decide["recipes"] = orphan_recipes

    expired_armed = con.execute(
        "SELECT count(*) c FROM armed WHERE expires_at IS NOT NULL AND expires_at < ?",
        (now.isoformat(),)).fetchone()["c"]
    orphan_samples = con.execute(
        "SELECT count(*) c FROM samples WHERE brew_id NOT IN (SELECT id FROM brews)").fetchone()["c"]
    orphan_phases = con.execute(
        "SELECT count(*) c FROM phases WHERE brew_id NOT IN (SELECT id FROM brews)").fetchone()["c"]

    counts = {t: len(v) for t, v in sweepable.items()}
    if expired_armed:
        counts["expired_armed"] = expired_armed
    if orphan_samples:
        counts["orphan_samples"] = orphan_samples
    if orphan_phases:
        counts["orphan_phases"] = orphan_phases

    if apply:
        for table, rows in sweepable.items():
            con.executemany(f"DELETE FROM {table} WHERE id = ?", [(r["id"],) for r in rows])
        if expired_armed:
            con.execute("DELETE FROM armed WHERE expires_at IS NOT NULL AND expires_at < ?",
                        (now.isoformat(),))
        if orphan_samples:
            con.execute("DELETE FROM samples WHERE brew_id NOT IN (SELECT id FROM brews)")
        if orphan_phases:
            con.execute("DELETE FROM phases WHERE brew_id NOT IN (SELECT id FROM brews)")

    out: dict = {
        "retain_days": days,
        "cutoff": cutoff,
        "applied": bool(apply),
        ("removed" if apply else "would_remove"): counts,
        "total": sum(counts.values()),
        "swept": {t: [r["name"] for r in v] for t, v in sweepable.items()},
    }
    if decide:
        out["needs_a_decision"] = decide
        out["note"] = ("recipes and library rows with details somebody typed are never swept "
                       "automatically — ask before removing them with delete_recipe / "
                       "delete_library_item")
    return out
