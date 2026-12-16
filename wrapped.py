"""Brew Wrapped: highlights of one period, built only from brews that pass validation."""
from __future__ import annotations

import statistics
from collections import Counter
from datetime import datetime, timedelta

PERIODS = {"1m": 30, "3m": 90, "1y": 365}     # days
MIN_BREWED_G = 5.0      # a timer tap on an empty scale lasts long enough to save, but isn't a brew
MIN_HELD_SAMPLES = 20   # ~2 s at the scale's 10 Hz: a real brew holds weight, a knock doesn't
PEAK_HELD_SAMPLES = 10  # the peak is the weight held for ~1 s, so a brief knock can't set it
TOP_N = 3
FAVOURITES = ("method", "recipe", "bean", "grinder", "brewer")


def problem(b: dict, curve: tuple[float, int] | None, failed: set[int]) -> str | None:
    """Why a brew can't be trusted in a summary, or None if it can. curve is (peak_g, held):
    the heaviest weight the kept curve held for PEAK_HELD_SAMPLES, and how many samples sat
    at MIN_BREWED_G or more.

    Judged on the whole curve, not final_weight_g, which is read off the last few samples — a
    cup lifted before the timer stops would make a real brew look empty. And on held weight,
    not the peak alone: suspects() can't see the edges of a curve, so a knock there would pass."""
    if b["id"] in failed:
        return "reprocess_failed"           # its metrics are still the stale ones
    if curve is None:
        return "no_curve"
    if curve[1] < MIN_HELD_SAMPLES:
        return "nothing_brewed"
    if (b.get("metrics") or {}).get("suspect_spikes"):
        return "unresolved_spikes"
    return None


def _longest_streak(days: list) -> int:
    best = run = 1
    for a, b in zip(days, days[1:]):
        run = run + 1 if b - a == timedelta(days=1) else 1
        best = max(best, run)
    return best


def _brewed(b: dict, peak: float) -> float:
    """Grams a brew put out. total_water_g nets out AeroPress press force, so it wins when set.
    Espresso yield_g is the max of the last few samples: lifting the cup before the timer stops
    makes it ~0 or, with the cup tared on, a large negative. The held peak of the curve can't go wrong that way."""
    water = (b.get("metrics") or {}).get("total_water_g") or 0
    return water if water > 0 else peak


def summarize(rows: list[dict], curves: dict[int, tuple[float, int]], failed: set[int]) -> dict:
    """rows are brew_out() dicts; curves maps brew id -> (peak_g, held) for brews with samples;
    failed holds stale brews that could not be re-derived."""
    excluded: dict[str, list[int]] = {}
    good = []
    for b in rows:
        if why := problem(b, curves.get(b["id"]), failed):
            excluded.setdefault(why, []).append(b["id"])
        else:
            good.append(b)
    out: dict = {"brews": len(good), "validation": {"checked": len(rows), "excluded": excluded}}
    if not good:
        return out

    when = [datetime.fromisoformat(b["started_at"]).astimezone() for b in good]
    days = sorted({w.date() for w in when})
    doses = [b["dose_g"] for b in good if b.get("dose_g")]
    ratings = [b["rating"] for b in good if b.get("rating")]
    brewed = [_brewed(b, curves[b["id"]][0]) for b in good]
    out.update(
        brew_days=len(days),
        longest_streak_days=_longest_streak(days),
        busiest_weekday=Counter(w.strftime("%A") for w in when).most_common(1)[0][0],
        usual_hour=f"{Counter(w.hour for w in when).most_common(1)[0][0]:02d}:00",
        minutes_brewing=round(sum(b.get("duration_s") or 0 for b in good) / 60),
        brewed_g=round(sum(brewed)),
        favourites={k: c.most_common(TOP_N) for k in FAVOURITES
                    if (c := Counter(b[k] for b in good if b.get(k)))},
        # so a figure is never presented as covering more brews than it does
        coverage={"dose": len(doses), "rating": len(ratings),
                  "tds": sum(bool(b.get("tds")) for b in good)},
    )
    if doses:
        out["coffee_g"] = round(sum(doses))
    if ratings:
        out["avg_rating"] = round(statistics.mean(ratings), 2)
        best = max((b for b in good if b.get("rating")), key=lambda b: (b["rating"], b["started_at"]))
        out["best_brew"] = {k: best[k] for k in ("id", "started_local", "method", "recipe", "bean",
                                                 "grind_setting", "rating", "tasting_notes") if k in best}
    return out
