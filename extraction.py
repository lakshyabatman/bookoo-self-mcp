"""Extraction maths: dose + beverage mass + TDS -> extraction yield.

    EY% = (beverage mass x TDS%) / dose

The catch is the beverage mass, and it is the reason this is a module rather than one line
at the call site. For espresso the scale sits under the cup, so the recorded yield IS the
beverage. For every brewer that sits ON the scale (V60, Switch, AeroPress) the recorded
weight is water POURED, and a chunk of it never leaves the bed: a wet puck holds back
roughly LRR grams per gram of dry coffee. So

    beverage = water_poured - dose x LRR

and that assumption has to stay visible rather than get buried in a number, because at
15 g / 250 g an LRR of 1.8 vs 2.2 moves EY by about half a point and the user may well
have weighed the cup instead. `beverage_g` on the brew always wins when it is recorded.

Numbers: LRR ~2.0 for a paper-filter cone is the usual figure; immersion retains slightly
more (nothing presses the bed), a pressed AeroPress slightly less. SCA's happy window is
18-22% EY; the TDS bands are the conventional brew-control-chart ones.
"""
from __future__ import annotations

# Liquid retained per gram of dry coffee, by what's sitting on the scale.
LRR = {"pourover": 2.0, "switch": 2.0, "immersion": 2.1, "aeropress": 1.7}
LRR_DEFAULT = 2.0

EY_TARGET = (18.0, 22.0)
TDS_TARGET = {"espresso": (7.0, 12.0)}
TDS_TARGET_DEFAULT = (1.15, 1.45)        # filter / immersion

# A TDS reading this far outside the band for the method is almost certainly the wrong
# unit (an espresso entered as 1.4 instead of 14, or a refractometer's raw Brix).
TDS_SANITY = {"espresso": (3.0, 25.0)}
TDS_SANITY_DEFAULT = (0.4, 3.0)


def target_tds(method: str | None) -> tuple[float, float]:
    return TDS_TARGET.get(method or "", TDS_TARGET_DEFAULT)


def beverage_mass(method: str | None, out_g: float | None, dose_g: float | None,
                  measured_g: float | None = None) -> tuple[float | None, str]:
    """(beverage grams, how we got there). Espresso is measured directly; anything brewed
    on the scale has to have the retained water subtracted."""
    if measured_g:
        return float(measured_g), "weighed in the cup"
    if out_g is None:
        return None, "no output weight recorded"
    if method == "espresso":
        return float(out_g), "espresso yield, weighed in the cup"
    if not dose_g:
        return None, "need the dose to subtract water retained by the bed"
    lrr = LRR.get(method or "", LRR_DEFAULT)
    bev = round(out_g - dose_g * lrr, 1)
    if bev <= 0:
        return None, f"{out_g} g water is less than the bed would retain ({dose_g} g x {lrr})"
    return bev, (f"{out_g} g poured - {dose_g} g x {lrr} retained (estimated; "
                 f"weigh the cup and pass beverage_g to drop the assumption)")


def _band(v: float, lo: float, hi: float) -> str:
    return "under" if v < lo else "over" if v > hi else "in"


def extraction(method: str | None, dose_g: float | None, out_g: float | None,
               tds_pct: float | None, beverage_g: float | None = None) -> dict | None:
    """Extraction yield and a verdict, or None when there isn't enough to work with."""
    if not tds_pct or not dose_g:
        return None
    bev, basis = beverage_mass(method, out_g, dose_g, beverage_g)
    if bev is None:
        return {"tds_pct": tds_pct, "note": f"cannot compute EY: {basis}"}

    tlo, thi = target_tds(method)
    slo, shi = TDS_SANITY.get(method or "", TDS_SANITY_DEFAULT)
    if not slo <= tds_pct <= shi:
        # Stop here rather than warn and carry on. An espresso typed as 1.4 instead of 14 computes
        # to a 3% EY, which is not a weak shot but a typo, and anything downstream — a verdict, an
        # average in brew_stats — would be presenting it as a measurement.
        return {"tds_pct": tds_pct, "beverage_g": bev, "beverage_basis": basis,
                "tds_warning": (f"{tds_pct}% TDS is well outside the usual {slo}-{shi}% for "
                                f"{method or 'this method'} — check the units"),
                "note": "no extraction yield computed from a reading this far out of band; "
                        "correct the tds and it will compute"}

    ey = round(bev * tds_pct / dose_g, 2)
    out: dict = {
        "tds_pct": tds_pct,
        "beverage_g": bev,
        "beverage_basis": basis,
        "ey_pct": ey,
        "beverage_ratio": f"1:{bev / dose_g:.2f}",
        "ey_band": _band(ey, *EY_TARGET),
        "tds_band": _band(tds_pct, tlo, thi),
        "targets": {"ey_pct": list(EY_TARGET), "tds_pct": [tlo, thi]},
    }
    out["verdict"] = verdict(out)
    return out


def verdict(e: dict) -> str:
    """One sentence: how extracted, how strong, and which lever moves which."""
    ey, tds = e["ey_pct"], e["tds_pct"]
    strength = {"under": "weak", "in": "on target for strength", "over": "strong"}[e["tds_band"]]
    if e["ey_band"] == "in":
        head = f"{ey}% EY — in the 18-22% sweet spot"
    elif e["ey_band"] == "under":
        head = f"{ey}% EY — under-extracted, expect sour/thin; go finer or extend the brew"
    else:
        head = f"{ey}% EY — over-extracted, expect bitter/drying; go coarser or cut it shorter"
    return f"{head}. At {tds}% TDS it's {strength}" + (
        " — change the ratio, not the grind, to fix that." if e["tds_band"] != "in" else ".")
