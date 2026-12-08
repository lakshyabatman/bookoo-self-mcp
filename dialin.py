"""Dial-in advisor: read the brews already logged for a bean/recipe and say what to change next.

Deliberately a rule engine over the signals the log actually holds, strongest first:

  1. extraction yield   measured, so it names the direction outright (under 18% -> finer)
  2. tasting notes      sour/bitter vocabulary, when there is no refractometer
  3. ratings vs grind   move toward whatever the user scored highest
  4. timing             a stalled drawdown or a 19 s shot is a grind problem whatever the taste

EY and TDS are separate levers and are kept separate: grind/time moves EY (how much coffee
came out), ratio moves TDS (how concentrated it is). Conflating them is the classic dial-in
mistake, so a strength note never recommends a grind change.

Every suggestion carries the brews it came from, and `varied` says which other variables moved
across the set — because if the grind AND the dose AND the water all changed, nothing here is a
controlled comparison and the user deserves to be told that rather than handed a confident number.
"""
from __future__ import annotations

import re
import statistics

import extraction as ex

UNDER_WORDS = ("sour", "sharp", "acidic", "tart", "thin", "weak", "watery", "hollow",
               "empty", "salty", "lemon", "underdeveloped", "under-extracted", "citric")
OVER_WORDS = ("bitter", "harsh", "dry", "drying", "astringent", "burnt", "ashy", "woody",
              "hard", "bite", "over-extracted", "overextracted", "rough")

RECENT = 5             # how many brews count as "where I am now"
DEFAULT_GRIND_STEP = 0.2
EY_SLOP = 0.5          # don't chase the last half point

# Timing band that points at the grind regardless of taste. Espresso only, and deliberately so:
# for a brewer sitting on the scale nothing moves during drawdown (the water was already counted
# as it was poured), so the recorded drawdown is mostly "how long until the user pressed stop".
# It is not a choking signal, and treating it as one fires on every normal cone brew.
SHOT_TIME = (22.0, 34.0)        # espresso, from first drip-ish; wide on purpose


def _num(v) -> float | None:
    """Grind settings are free text ('7.2', '18 clicks', 'setting 4') — pull a number out."""
    if v is None:
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", str(v))
    return float(m.group()) if m else None


def taste_signal(notes: str | None) -> int:
    """-1 = tastes under-extracted, +1 = over-extracted, 0 = no signal."""
    if not notes:
        return 0
    t = notes.lower()
    under = sum(w in t for w in UNDER_WORDS)
    over = sum(w in t for w in OVER_WORDS)
    return 0 if under == over else (-1 if under > over else 1)


def _grind_step(values: list[float]) -> float:
    """The smallest move the user actually makes on this grinder, so advice is in their units."""
    gaps = sorted({round(abs(a - b), 3) for a in values for b in values if a != b})
    return next((g for g in gaps if g > 0), DEFAULT_GRIND_STEP)


def _row(b: dict) -> dict:
    m = b.get("metrics") or {}
    e = b.get("extraction") or {}
    return {
        "id": b.get("id"),
        "when": b.get("started_local"),
        "grind": b.get("grind_setting"),
        "grind_n": _num(b.get("grind_setting")),
        "dose_g": b.get("dose_g"),
        "temp_c": b.get("water_temp_c"),
        "ratio": b.get("ratio"),
        "rating": b.get("rating"),
        "ey_pct": e.get("ey_pct"),
        "tds_band": e.get("tds_band"),
        "taste": taste_signal(b.get("tasting_notes")),
        "notes": b.get("tasting_notes"),
        "time_s": m.get("shot_time_s") or m.get("total_time_s"),
        "drawdown_s": m.get("drawdown_s") or m.get("steep_drawdown_s"),
    }


def _varied(rows: list[dict]) -> dict:
    out = {}
    for k in ("grind", "dose_g", "temp_c", "ratio"):
        vals = [r[k] for r in rows if r[k] is not None]
        if len(set(map(str, vals))) > 1:
            out[k] = sorted(set(map(str, vals)))
    return out


def _grind_advice(rows: list[dict], direction: int, why: str, basis: list[int],
                  confidence: str) -> dict:
    """direction: -1 finer, +1 coarser. Expressed on the user's own dial where we can."""
    s = {"change": "grind", "direction": "finer" if direction < 0 else "coarser",
         "why": why, "from_brews": basis, "confidence": confidence}
    nums = [r["grind_n"] for r in rows if r["grind_n"] is not None]
    current = next((r for r in rows if r["grind_n"] is not None), None)
    if current:
        step = _grind_step(nums) if len(set(nums)) > 1 else DEFAULT_GRIND_STEP
        # On most dials a smaller number is finer; say both so an inverted grinder is obvious.
        target = round(current["grind_n"] + direction * step, 3)
        s["from"] = current["grind"]
        s["try"] = f"{target:g}"
        s["step"] = step
        s["caveat"] = ("assumes a lower number is finer on this grinder — invert it if yours "
                       "goes the other way")
    return s


def suggest(brews: list[dict], method: str | None = None) -> dict:
    """brews: newest first, as list_brews returns them."""
    if not brews:
        return {"n_brews": 0, "advice": "nothing logged yet for that filter — brew one and rate it"}

    rows = [_row(b) for b in brews]
    recent = rows[:RECENT]
    suggestions: list[dict] = []
    basis: list[str] = []

    # ---- 1. extraction yield: the only signal that measures rather than infers
    eys = [(r["id"], r["ey_pct"]) for r in recent if r["ey_pct"]]
    if eys:
        mean_ey = round(statistics.mean(v for _, v in eys), 2)
        lo, hi = ex.EY_TARGET
        basis.append(f"EY {mean_ey}% across {len(eys)} measured brew(s) (target {lo}-{hi}%)")
        if mean_ey < lo - EY_SLOP:
            suggestions.append(_grind_advice(
                recent, -1, f"EY is {mean_ey}%, {round(lo - mean_ey, 2)} points under the "
                            f"{lo}% floor — not enough is coming out of the coffee",
                [i for i, _ in eys], "high" if len(eys) >= 2 else "medium"))
        elif mean_ey > hi + EY_SLOP:
            suggestions.append(_grind_advice(
                recent, +1, f"EY is {mean_ey}%, {round(mean_ey - hi, 2)} points over the "
                            f"{hi}% ceiling — you're pulling out too much",
                [i for i, _ in eys], "high" if len(eys) >= 2 else "medium"))
        else:
            suggestions.append({"change": "nothing", "why": f"EY {mean_ey}% is in the "
                                f"{lo}-{hi}% window — the grind is where it should be",
                                "from_brews": [i for i, _ in eys], "confidence": "high"})

    # ---- 2. taste vocabulary, when nobody owns a refractometer
    if not eys:
        votes = [(r["id"], r["taste"]) for r in recent if r["taste"]]
        net = sum(v for _, v in votes)
        if net:
            d = -1 if net < 0 else 1
            word = "sour/thin" if net < 0 else "bitter/drying"
            basis.append(f"{len(votes)} of the last {len(recent)} brews read as {word}")
            suggestions.append(_grind_advice(
                recent, d, f"tasting notes read as {word} on {len(votes)} recent brew(s), "
                           f"which is the classic {'under' if net < 0 else 'over'}-extraction "
                           f"signature — no TDS logged, so this is from the words alone",
                [i for i, _ in votes], "medium" if len(votes) >= 2 else "low"))

    # ---- 3. ratings: move toward the grind that actually scored best
    rated = [r for r in rows if r["rating"] and r["grind_n"] is not None]
    best = max(rated, key=lambda r: (r["rating"], r["id"] or 0), default=None)
    if best and not any(s["change"] == "grind" for s in suggestions):
        others = [r for r in rated if r["id"] != best["id"]]
        if others and best["grind_n"] != recent[0]["grind_n"] and recent[0]["grind_n"] is not None:
            d = -1 if best["grind_n"] < recent[0]["grind_n"] else 1
            suggestions.append({
                "change": "grind", "direction": "back to your best",
                "from": recent[0]["grind"], "try": best["grind"],
                "why": f"brew {best['id']} at {best['grind']} rated {best['rating']}/5, higher "
                       f"than anything since; you're currently at {recent[0]['grind']}",
                "from_brews": [best["id"]], "confidence": "medium",
                "direction_hint": "finer" if d < 0 else "coarser"})
        basis.append(f"best rated: brew {best['id']} at {best['grind']} ({best['rating']}/5)")

    # ---- 4. strength is a ratio problem, never a grind problem
    bands = [r["tds_band"] for r in recent if r["tds_band"]]
    if bands and len(set(bands)) == 1 and bands[0] != "in":
        weak = bands[0] == "under"
        suggestions.append({
            "change": "ratio", "direction": "less water" if weak else "more water",
            "why": f"TDS sits {'below' if weak else 'above'} the "
                   f"{ex.target_tds(method)[0]}-{ex.target_tds(method)[1]}% band, so the cup is "
                   f"{'weak' if weak else 'strong'}. That's concentration, not extraction — "
                   f"change the ratio and leave the grind alone",
            "from_brews": [r["id"] for r in recent if r["tds_band"]], "confidence": "high"})

    # ---- 5. timing, which points at the grind whatever the taste says
    if method == "espresso":
        times = [(r["id"], r["time_s"]) for r in recent if r["time_s"]]
        if times:
            mt = round(statistics.mean(v for _, v in times), 1)
            if mt < SHOT_TIME[0] or mt > SHOT_TIME[1]:
                fast = mt < SHOT_TIME[0]
                suggestions.append({
                    "change": "grind", "direction": "finer" if fast else "coarser",
                    "why": f"shots average {mt} s, outside {SHOT_TIME[0]}-{SHOT_TIME[1]} s — "
                           f"the puck is flowing too {'fast' if fast else 'slow'}",
                    "from_brews": [i for i, _ in times], "confidence": "high"})

    # de-duplicate conflicting grind calls: keep the highest-confidence one, flag the clash
    grinds = [s for s in suggestions if s["change"] == "grind"]
    rank = {"high": 3, "medium": 2, "low": 1}
    conflict = None
    if len({s["direction"] for s in grinds}) > 1:
        conflict = ("signals disagree on the grind: " +
                    "; ".join(f"{s['direction']} ({s['confidence']}) — {s['why']}" for s in grinds))
        keep = max(grinds, key=lambda s: rank[s["confidence"]])
        suggestions = [s for s in suggestions if s["change"] != "grind" or s is keep]

    missing = [what for what, have in (
        ("tds — a refractometer reading turns all of this from inference into measurement",
         any(r["ey_pct"] for r in recent)),
        ("rating — even 1-5 lets the log tell good from bad", any(r["rating"] for r in rows)),
        ("tasting_notes", any(r["notes"] for r in rows)),
        ("grind_setting — without it there is nothing to adjust", any(r["grind"] for r in rows)),
    ) if not have]

    out = {
        "n_brews": len(rows),
        "considered": len(recent),
        "suggestions": suggestions or [{"change": "nothing",
                                        "why": "no signal either way in what's logged",
                                        "confidence": "low"}],
        "basis": basis,
        "varied": _varied(recent),
        "recent": [{k: v for k, v in r.items() if v is not None and k != "grind_n"}
                   for r in recent],
    }
    if conflict:
        out["conflict"] = conflict
    if out["varied"]:
        out["caveat"] = ("more than one variable moved across these brews, so none of this is a "
                         "controlled comparison — change one thing at a time to dial in faster")
    if missing:
        out["to_sharpen_this"] = missing
    return out
