"""Brew Wrapped: highlights of one period, built only from brews that pass validation."""
from __future__ import annotations

import statistics
from collections import Counter, deque
from datetime import datetime, timedelta

PERIODS = {"1m": 30, "3m": 90, "1y": 365}     # days
MIN_BREWED_G = 5.0      # a timer tap on an empty scale lasts long enough to save, but isn't a brew
# ~2 s at the scale's 10 Hz. suspects() flags excursions up to 2 s except in the 1.5 s at each
# edge of a curve, so weight held this long is either flagged there or is real brewing.
MIN_HELD_SAMPLES = 20
TOP_N = 3
FAVOURITES = ("method", "recipe", "bean", "grinder", "brewer")


def gain(weights: list[float]) -> float:
    """Grams a curve put on the scale: the heaviest weight held for MIN_HELD_SAMPLES in a row,
    over the weight it started at.

    Not final_weight_g, read off the last few samples, which a cup lifted before the timer stops
    takes to ~0 or below. Not the single heaviest sample, which a knock at an edge of the curve,
    where suspects() can't see, would set. And over the start, so a brewer left on the scale
    untared doesn't count as coffee."""
    n = len(weights)
    if n < MIN_HELD_SAMPLES:
        return 0.0
    best, window = float("-inf"), deque()   # indices of rising weights: window[0] is the min
    for i, w in enumerate(weights):
        while window and weights[window[-1]] >= w:
            window.pop()
        window.append(i)
        if window[0] <= i - MIN_HELD_SAMPLES:
            window.popleft()
        if i >= MIN_HELD_SAMPLES - 1:
            best = max(best, weights[window[0]])
    return best - min(weights[:MIN_HELD_SAMPLES])


def problem(b: dict, gain_g: float | None, failed: set[int]) -> str | None:
    """Why a brew can't be trusted in a summary, or None if it can. gain_g is gain() of its kept
    curve, None when it has no samples."""
    if b["id"] in failed:
        return "reprocess_failed"           # its metrics are still the stale ones
    if gain_g is None:
        return "no_curve"
    if gain_g < MIN_BREWED_G:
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


def _brewed(b: dict, gain_g: float) -> float:
    """Grams a brew put out. total_water_g nets out AeroPress press force, but reads absolute
    weight, so it's capped at the curve's gain. Espresso has none: its yield_g goes wrong the
    way final_weight_g does, so it's the gain."""
    water = (b.get("metrics") or {}).get("total_water_g") or 0
    return min(water, gain_g) if water > 0 else gain_g


def summarize(rows: list[dict], gains: dict[int, float], failed: set[int]) -> dict:
    """rows are brew_out() dicts; gains maps brew id -> gain() for brews with kept samples;
    failed holds stale brews that could not be re-derived."""
    excluded: dict[str, list[int]] = {}
    good = []
    for b in rows:
        if why := problem(b, gains.get(b["id"]), failed):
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
    brewed = [_brewed(b, gains[b["id"]]) for b in good]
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
