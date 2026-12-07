"""Turn a raw weight curve into phases + per-method metrics, and score it against a recipe.

Bump DETECTOR_VERSION whenever the logic changes; `brewd.py --reprocess` re-runs it over old brews.

Assumptions about what's on the scale (tared before starting):
  espresso   cup only                 -> weight = espresso out
  pour-over  brewer + server          -> weight = water poured (drawdown is invisible)
  aeropress  aeropress on cup/server  -> weight = water poured; pressing adds hand force
"""
from __future__ import annotations

import statistics

DETECTOR_VERSION = 3
POUR_RATE = 1.0        # g/s above this = pouring
MIN_POUR_S = 0.8
MERGE_GAP_S = 1.5
PRESS_DROP_G = 15      # a "pour" whose weight later falls by this much was a press

# Spike detection (knocking the scale, swirling the brewer). Deliberately conservative:
# a false positive throws away real data, so prefer missing a small spike.
SPIKE_WINDOW_S = 1.5   # half-width of the rolling median window
SPIKE_MAD = 4.0        # flag |w - median| > this many MADs ...
SPIKE_MIN_G = 3.0      # ... and at least this many grams, so scale noise never qualifies
SPIKE_MAX_S = 2.0      # longer excursions are real brewing (e.g. an AeroPress press), not a knock

# Espresso flow stability. A puck that channels gives up its water unevenly, so the derived
# rate wanders even when the shot time and yield look fine. Measured on the derivative rather
# than the scale's own flow field, which is smoothed by the firmware.
RAMP_S = 3.0           # ignore the ramp right after first drip; it is always steep
FLOW_WINDOW_S = 1.0    # wider than the pour detector's 0.5 s: scale noise differentiates into
                       # fake wander, and real channelling develops over seconds anyway
CHANNEL_CV = 0.25      # above this the flow is wandering enough to be worth mentioning
TAIL_DEAD_G = 0.2      # weight within this of final => the shot is over, stop measuring flow


Sample = list  # [t_s, weight_g, flow_gps]


def _rate(s: list[Sample], window: float = 0.5) -> list[float]:
    """Weight derivative (g/s) over a trailing window — independent of the scale's own smoothing."""
    out, j = [], 0
    for i, (t, w, _) in enumerate(s):
        while s[j][0] < t - window:
            j += 1
        dt = t - s[j][0]
        out.append((w - s[j][1]) / dt if dt > 0 else 0.0)
    return out


def _segments(s: list[Sample]) -> list[tuple[int, int]]:
    """Index ranges where the weight is rising fast (pours, or a press)."""
    r = _rate(s)
    segs, start = [], None
    for i, v in enumerate(r):
        if v > POUR_RATE and start is None:
            start = i
        elif v <= POUR_RATE and start is not None:
            segs.append((start, i)); start = None
    if start is not None:
        segs.append((start, len(s) - 1))
    merged: list[tuple[int, int]] = []
    for a, b in segs:                                  # stitch short wobbles back together
        if merged and s[a][0] - s[merged[-1][1]][0] < MERGE_GAP_S:
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    return [(a, b) for a, b in merged if s[b][0] - s[a][0] >= MIN_POUR_S]


def _settled(s: list[Sample], i: int) -> float:
    """Weight just after index i — the stream settles ~1 s after a pour stops."""
    return max(w for _, w, _ in s[i:i + 10])


def _phase(kind: str, s: list[Sample], a: int, b: int, water: float | None = None) -> dict:
    dt = s[b][0] - s[a][0]
    to_g = _settled(s, b)
    return {"kind": kind, "start_ms": int(s[a][0] * 1000), "end_ms": int(s[b][0] * 1000),
            "to_g": round(to_g, 1),
            "water_g": round(water if water is not None else to_g - s[a][1], 1),
            "avg_flow_gps": round((s[b][1] - s[a][1]) / dt, 2) if dt > 0 else 0.0}


def _press(s: list[Sample], segs: list[tuple[int, int]]) -> tuple[int, int, float, float] | None:
    """Last rising segment whose peak is followed by a clear drop => AeroPress press."""
    if not segs:
        return None
    a, _ = segs[-1]
    peak_i = max(range(a, len(s)), key=lambda i: s[i][1])
    after = min(w for _, w, _ in s[peak_i:])
    if s[peak_i][1] - after < PRESS_DROP_G:
        return None
    base = s[a][1]                                     # liquid weight before pressing
    end = next((i for i in range(peak_i, len(s)) if s[i][1] <= base + 10), len(s) - 1)
    return a, end, base, s[peak_i][1] - base


def _rolling_median(s: list[Sample]) -> list[float]:
    out, lo, hi = [], 0, 0
    for t, _, _ in s:
        while s[lo][0] < t - SPIKE_WINDOW_S:
            lo += 1
        while hi < len(s) and s[hi][0] <= t + SPIKE_WINDOW_S:
            hi += 1
        out.append(statistics.median(w for _, w, _ in s[lo:hi]))
    return out


def suspects(s: list[Sample]) -> list[dict]:
    """Sample ranges that look like artefacts rather than brewing — a knocked scale or a swirl.

    Hampel filter: a centred rolling median tracks the real curve even while it ramps steeply, but
    ignores a short excursion, so anything far off that median is an artefact — up-spikes and dips
    alike. Only *brief* excursions count, which is what keeps a real AeroPress press (tens of
    seconds) from being mistaken for a knock. Deliberately takes no `method`: a spike can make a
    brew classify as aeropress, so a method-based guard would shield the very spike that caused it.
    """
    if len(s) < 10:
        return []
    med = _rolling_median(s)
    dev = [w - m for (_, w, _), m in zip(s, med)]
    mad = statistics.median(abs(d) for d in dev) or 0.0
    cut = max(SPIKE_MAD * mad, SPIKE_MIN_G)

    # Only judge samples with a full window either side: a one-sided window lags on a steep
    # pour and would flag the start of every brew.
    first, last = s[0][0], s[-1][0]
    flagged = [i for i, (t, _, _) in enumerate(s)
               if t - first >= SPIKE_WINDOW_S and last - t >= SPIKE_WINDOW_S
               and abs(dev[i]) > cut]

    ranges: list[dict] = []
    for i in flagged:
        if ranges and i - ranges[-1]["_last"] <= 3:    # stitch across a sample or two of recovery
            ranges[-1].update(_last=i, to_ms=int(s[i][0] * 1000))
            ranges[-1]["peak_dev_g"] = max(ranges[-1]["peak_dev_g"], round(abs(dev[i]), 1))
        else:
            ranges.append({"from_ms": int(s[i][0] * 1000), "to_ms": int(s[i][0] * 1000),
                           "peak_dev_g": round(abs(dev[i]), 1), "_last": i})
    # Anything sustained is real brewing, not an artefact — an AeroPress press is the case that
    # matters, and this is what stops it being flagged. (The median window already tracks
    # excursions longer than itself; this makes the limit explicit rather than implied.)
    out = []
    for r in ranges:
        del r["_last"]
        if (r["to_ms"] - r["from_ms"]) / 1000 <= SPIKE_MAX_S:
            r["reason"] = "weight jumped off the curve and came back — scale knocked or swirled"
            out.append(r)
    return out


def _shape(s: list[Sample]) -> tuple[list[tuple[int, int]], tuple | None]:
    """Rising segments and the press, if any. The expensive half of this module, and both
    classify() and analyze() need it, so it is computed once and handed to both."""
    segs = _segments(s)
    return segs, _press(s, segs)


def classify(s: list[Sample], shape: tuple | None = None) -> str:
    if not s:
        return "pourover"
    _, press = shape if shape is not None else _shape(s)
    if press:
        return "aeropress"
    if max(w for _, w, _ in s) < 100 and s[-1][0] < 90:
        return "espresso"
    return "pourover"


def derive(s: list[Sample], method: str | None = None) -> tuple[str, list[dict], dict]:
    """One pass over a curve: (method, phases, metrics). Pass method=None to auto-detect —
    the segment/press analysis is shared with the classifier instead of being redone."""
    shape = _shape(s) if s else ([], None)
    m = method or classify(s, shape)
    phases, metrics = analyze(s, m, shape)
    return m, phases, metrics


def analyze(s: list[Sample], method: str, shape: tuple | None = None) -> tuple[list[dict], dict]:
    """Returns (phases, metrics) for a brew."""
    phases, metrics = _analyze(s, method, shape)
    for i, p in enumerate(phases):
        p["seq"] = i
    return phases, metrics


def _espresso_flow(s: list[Sample], drip: int, end: int) -> dict:
    """Flow stability over the extraction, from the weight derivative.

    A shot can hit 36 s and 38 g and still have channelled; what gives it away is the rate
    wandering. `flow_cv` is the coefficient of variation once the ramp is over, and
    `decline_pct` is how far the flow fell from its peak by the end — a puck that collapses
    or a channel that opens both show up there.
    """
    if drip is None or end - drip < 10:
        return {}
    # Stop where the weight stops rising. The recorder keeps sampling for a couple of seconds
    # after the pump does (to catch drips), and that dead tail is not wandering flow.
    final = max(w for _, w, _ in s)
    stop = max((i for i in range(drip, end + 1) if s[i][1] < final - TAIL_DEAD_G), default=drip)
    if stop - drip < 10:
        return {}
    r = _rate(s, window=FLOW_WINDOW_S)
    t0 = s[drip][0] + RAMP_S
    stable = [v for (t, _, _), v in zip(s[drip:stop + 1], r[drip:stop + 1]) if t >= t0 and v > 0]
    if len(stable) < 8:
        return {}
    mean = statistics.mean(stable)
    if mean <= 0:
        return {}
    cv = statistics.pstdev(stable) / mean
    tail = stable[-max(3, len(stable) // 4):]
    out = {"flow_cv": round(cv, 3),
           "decline_pct": round((1 - statistics.mean(tail) / max(stable)) * 100, 1)}
    if cv > CHANNEL_CV:
        out["flow_unstable"] = True        # uneven extraction: suspect channelling or distribution
    return out


def _analyze(s: list[Sample], method: str, shape: tuple | None = None) -> tuple[list[dict], dict]:
    if len(s) < 5:
        return [], {}
    end = len(s) - 1
    final = round(max(w for _, w, _ in s[-20:]), 1)

    if method == "espresso":
        drip = next((i for i in range(len(s))
                     if all(x[1] >= 0.5 for x in s[i:i + 10])), None)
        phases = []
        if drip is not None:
            if drip > 0:
                phases.append(_phase("preinfusion", s, 0, drip, water=0))
            phases.append(_phase("extraction", s, drip, end))
        flows = [f for _, _, f in s if f > 0.1]
        return phases, {
            "yield_g": final, "shot_time_s": round(s[end][0], 1),
            "ttfd_s": round(s[drip][0], 1) if drip is not None else None,
            "avg_flow_gps": round(statistics.mean(flows), 2) if flows else 0,
            "peak_flow_gps": round(max(flows), 2) if flows else 0,
            **_espresso_flow(s, drip, end),
        }

    segs, found_press = shape if shape is not None else _shape(s)
    press = found_press if method == "aeropress" else None
    pour_segs = segs[:-1] if press else segs
    phases: list[dict] = []
    for n, (a, b) in enumerate(pour_segs):
        if phases:                                     # gap since previous pour
            gap_kind = "bloom_rest" if n == 1 else "rest"
            phases.append({"kind": gap_kind, "start_ms": phases[-1]["end_ms"],
                           "end_ms": int(s[a][0] * 1000), "water_g": 0.0, "avg_flow_gps": 0.0})
        kind = "bloom" if n == 0 and len(pour_segs) > 1 and method != "aeropress" else "pour"
        phases.append(_phase(kind, s, a, b))
    last_pour_end = pour_segs[-1][1] if pour_segs else 0
    water = round(_settled(s, last_pour_end), 1) if pour_segs else final

    m: dict = {"total_water_g": water, "pours": len(pour_segs),
               "total_time_s": round(s[end][0], 1)}
    if pour_segs:
        m["first_pour_rate_gps"] = phases[0]["avg_flow_gps"]
    if len(pour_segs) > 1 and method != "aeropress":
        m["bloom_g"] = phases[0]["water_g"]
        m["bloom_s"] = round(s[pour_segs[1][0]][0] - s[pour_segs[0][0]][0], 1)

    if method == "aeropress":
        steep_from = s[last_pour_end][0]
        if press:
            pa, pb, base, force = press
            phases.append({"kind": "steep", "start_ms": int(steep_from * 1000),
                           "end_ms": int(s[pa][0] * 1000), "water_g": 0.0, "avg_flow_gps": 0.0})
            phases.append({**_phase("press", s, pa, pb, water=0), "avg_flow_gps": 0.0})
            m.update(steep_s=round(s[pa][0] - steep_from, 1), press_start_s=round(s[pa][0], 1),
                     press_s=round(s[pb][0] - s[pa][0], 1), press_peak_force_g=round(force, 1),
                     total_water_g=round(base, 1))
        else:
            m["steep_s"] = round(s[end][0] - steep_from, 1)
    else:
        kind = "steep_drawdown" if method in ("switch", "immersion") else "drawdown"
        if pour_segs and last_pour_end < end:
            phases.append({"kind": kind, "start_ms": int(s[last_pour_end][0] * 1000),
                           "end_ms": int(s[end][0] * 1000), "water_g": 0.0, "avg_flow_gps": 0.0})
            m[f"{kind}_s"] = round(s[end][0] - s[last_pour_end][0], 1)
    return phases, m


def adherence(recipe: dict | None, phases: list[dict], metrics: dict, dose_g: float | None) -> dict | None:
    """Compare planned recipe steps against what actually happened."""
    if not recipe:
        return None
    steps = recipe.get("steps") or []
    pours = [p for p in phases if p["kind"] in ("bloom", "pour")]
    out = []
    water_steps = [st for st in steps if st.get("kind") in ("bloom", "pour")]
    for i, st in enumerate(water_steps):
        actual = pours[i] if i < len(pours) else None
        row = {"step": i + 1, "kind": st["kind"], "target_at_s": st.get("at_s"),
               "target_to_g": st.get("to_g"),
               "actual_at_s": round(actual["start_ms"] / 1000, 1) if actual else None,
               "actual_to_g": actual.get("to_g") if actual else None}
        if actual and st.get("at_s") is not None:
            row["late_by_s"] = round(row["actual_at_s"] - st["at_s"], 1)
        if actual and st.get("to_g") is not None:
            row["over_by_g"] = round(row["actual_to_g"] - st["to_g"], 1)
        out.append(row)
    res: dict = {"steps": out}
    if len(pours) != len(water_steps):
        res["pour_count"] = {"target": len(water_steps), "actual": len(pours)}
    end = next((st for st in steps if st.get("kind") == "end"), None)
    total = metrics.get("total_time_s") or metrics.get("shot_time_s")
    if end and total is not None:
        res["total_time"] = {"target_s": end["at_s"], "actual_s": total,
                             "over_by_s": round(total - end["at_s"], 1)}
    out_g = metrics.get("total_water_g") or metrics.get("yield_g")
    target_out = recipe.get("water_g")
    if target_out and out_g is not None:
        res["output"] = {"target_g": target_out, "actual_g": out_g,
                         "over_by_g": round(out_g - target_out, 1)}
    dose = dose_g or recipe.get("dose_g")
    if dose and out_g:
        res["ratio"] = f"1:{out_g / dose:.2f}"
    return res
