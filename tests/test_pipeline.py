"""End-to-end checks on simulated brews: detection, storage, recipe adherence.
Run:  pip install pytest && pytest -q
"""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bookoo_proto as bk  # noqa: E402


@pytest.fixture()
def brewd(tmp_path, monkeypatch):
    import db
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test.db"))
    db.init()
    import brewd as b
    return b


def test_protocol_roundtrip():
    body = bytearray([0x03, 0x0B]) + (185_432).to_bytes(3, "big") + bytes([0, 0x2B]) \
        + (81237).to_bytes(3, "big") + bytes([0x2B]) + (421).to_bytes(2, "big") \
        + bytes([60]) + (150).to_bytes(2, "big") + bytes([1, 1, 0])
    r = bk.parse_status(bytes(body + bytes([bk.xor(body)])))
    assert r.t_ms == 185_432 and r.weight_g == 812.37 and r.flow_gps == 4.21   # 24-bit fields
    assert bk.parse_status(bytes(body + b"\x00")) is None                       # bad checksum
    assert bk.TARE.hex() == "030a01000008" and bk.RESET_TIMER.hex() == "030a0600000f"


def test_setting_commands():
    assert bk.set_dose(18.0).hex() == "030a0d00b4b0"        # 180 tenths
    assert bk.set_dose(15.5).hex() == "030a0d009b9f"
    assert bk.set_dose(0.05)[3:5] == b"\x00\x01"            # clamped to 0.1 g
    assert bk.set_dose(1500)[3:5] == b"\x27\x0f"            # clamped to 999.9 g
    for c in (bk.set_dose(18), bk.set_beep(3), bk.set_auto_off(30), bk.set_flow_smoothing(True)):
        assert len(c) == 6 and bk.xor(c[:-1]) == c[-1]
    assert bk.set_beep(99)[4] == 5 and bk.set_auto_off(1)[4] == 5    # ranges clamped


def test_settings_need_a_connected_scale(brewd):
    assert "error" in asyncio.run(brewd.scale_setting())                 # nothing to change
    assert "not connected" in asyncio.run(brewd.scale_setting(dose_g=18))["error"]


def test_espresso_autodetect(brewd):
    import sim
    bid = brewd.save_brew("2026-12-01T10:00:00+00:00", sim.run_session("espresso")[1])
    b = asyncio.run(brewd.get_brew(bid, curve_points=0))
    assert b["method"] == "espresso" and b["method_source"] == "auto"
    assert b["metrics"]["yield_g"] == pytest.approx(38, abs=0.5)
    assert b["metrics"]["ttfd_s"] == pytest.approx(7, abs=1)


def test_v60_with_recipe(brewd):
    import sim
    asyncio.run(brewd.save_recipe(
        "v60", "pourover", dose_g=15, water_g=250,
        steps=[{"kind": "bloom", "at_s": 0, "to_g": 50}, {"kind": "pour", "at_s": 45, "to_g": 150},
               {"kind": "pour", "at_s": 75, "to_g": 250}, {"kind": "end", "at_s": 180}]))
    asyncio.run(brewd.arm_brew(recipe="v60", bean="Test Bean"))
    bid = brewd.save_brew("2026-12-01T10:05:00+00:00", sim.run_session("v60")[1])
    b = asyncio.run(brewd.get_brew(bid, curve_points=0))
    assert b["recipe"] == "v60" and b["bean"] == "Test Bean"
    assert [p["kind"] for p in b["phases"]] == ["bloom", "bloom_rest", "pour", "rest", "pour", "drawdown"]
    steps = b["adherence"]["steps"]
    assert all(abs(s["over_by_g"]) < 2 for s in steps)
    assert steps[2]["late_by_s"] == pytest.approx(3, abs=0.5)
    # arm is single-use
    assert asyncio.run(brewd.scale_status())["armed"] is None


def test_clean_curves_have_no_suspects():
    """A false positive silently throws away real data, so this is the guard that matters most."""
    import phases as ph
    import sim
    for kind in ("espresso", "v60", "aeropress"):
        assert ph.suspects(sim.run_session(kind)[1]) == [], kind


def test_spike_is_found_and_sustained_features_are_not():
    import phases as ph
    import sim
    v60 = sim.run_session("v60")[1]
    sus = ph.suspects(sim.with_spike(v60, 150))
    assert len(sus) == 1 and sus[0]["peak_dev_g"] == pytest.approx(30, abs=6)
    assert sus[0]["from_ms"] == pytest.approx(150_000, abs=200)
    # a press lasts tens of seconds, so it is never mistaken for a knock
    assert ph.suspects(sim.run_session("aeropress")[1]) == []


def test_spike_breaks_method_and_cleaning_fixes_it(brewd):
    import sim
    spiked = sim.with_spike(sim.run_session("v60")[1], 150)
    bid = brewd.save_brew("2026-12-02T09:00:00+00:00", spiked)
    b = asyncio.run(brewd.get_brew(bid, curve_points=0))
    assert b["method"] == "aeropress"                      # the bug: a knock fools classify()
    assert b["metrics"]["suspect_spikes"] == 1             # flagged at save, nothing changed yet
    assert len(b["suspects"]) == 1

    r = asyncio.run(brewd.clean_brew(bid, auto=True))
    assert r["method_before"] == "aeropress" and r["method_now"] == "pourover"
    assert r["samples_dropped"] == 7
    b = asyncio.run(brewd.get_brew(bid, curve_points=0))
    assert [p["kind"] for p in b["phases"]] == ["bloom", "bloom_rest", "pour", "rest", "pour", "drawdown"]
    assert "suspects" not in b
    # raw samples are never deleted, so the edit is reversible
    assert asyncio.run(brewd.clean_brew(bid, undo=True))["method_now"] == "aeropress"


def test_cleaning_never_overrides_a_method_you_set(brewd):
    import sim
    bid = brewd.save_brew("2026-12-02T09:00:00+00:00", sim.with_spike(sim.run_session("v60")[1], 150))
    asyncio.run(brewd.annotate_brew(bid, method="switch"))
    asyncio.run(brewd.clean_brew(bid, auto=True))
    assert asyncio.run(brewd.get_brew(bid, curve_points=0))["method"] == "switch"


def test_delete_brew_cascades(brewd):
    import db
    import sim
    bid = brewd.save_brew("2026-12-02T09:00:00+00:00", sim.run_session("espresso")[1])
    d = asyncio.run(brewd.delete_brew(bid))
    assert d["deleted"] and d["samples_removed"] > 100
    con = db.connect()
    for table, col in (("brews", "id"), ("samples", "brew_id"), ("phases", "brew_id")):
        assert con.execute(f"SELECT count(*) FROM {table} WHERE {col} = ?", (bid,)).fetchone()[0] == 0
    assert "error" in asyncio.run(brewd.delete_brew(bid))


def test_aeropress_press_detected(brewd):
    import sim
    bid = brewd.save_brew("2026-12-01T10:10:00+00:00", sim.run_session("aeropress")[1])
    m = asyncio.run(brewd.get_brew(bid, curve_points=0))["metrics"]
    assert m["press_start_s"] == pytest.approx(90, abs=1)
    assert m["press_s"] == pytest.approx(30, abs=2)
    assert m["press_peak_force_g"] > 50


# ------------------------------------------------------------------ extraction yield

def test_beverage_mass_depends_on_what_is_on_the_scale():
    import extraction as ex
    # espresso: the cup is on the scale, so the yield IS the drink
    assert ex.beverage_mass("espresso", 38, 18)[0] == 38.0
    # V60: the brewer is on the scale, so the bed keeps dose x LRR of the water
    bev, basis = ex.beverage_mass("pourover", 250, 15)
    assert bev == pytest.approx(220.0) and "retained" in basis
    # a weighed cup always wins over the estimate
    assert ex.beverage_mass("pourover", 250, 15, measured_g=228)[0] == 228.0
    # nonsense in, honest None out
    assert ex.beverage_mass("pourover", 20, 15)[0] is None
    assert ex.beverage_mass("pourover", None, 15)[0] is None
    assert ex.beverage_mass("pourover", 250, None)[0] is None


def test_extraction_yield_and_verdicts():
    import extraction as ex
    e = ex.extraction("pourover", 15, 250, 1.38)
    assert e["ey_pct"] == pytest.approx(20.24, abs=0.01) and e["ey_band"] == "in"
    assert ex.extraction("espresso", 18, 38, 9.5)["ey_pct"] == pytest.approx(20.06, abs=0.01)
    assert ex.extraction("pourover", 15, 250, 1.10)["ey_band"] == "under"
    assert ex.extraction("pourover", 15, 250, 1.60)["ey_band"] == "over"
    # strength and extraction are separate levers and must read as such
    weak = ex.extraction("pourover", 15, 300, 1.00)
    assert weak["tds_band"] == "under" and "ratio, not the grind" in weak["verdict"]
    # no TDS or no dose => nothing claimed
    assert ex.extraction("pourover", 15, 250, None) is None
    assert ex.extraction("pourover", None, 250, 1.38) is None


def test_espresso_tds_in_the_wrong_unit_is_called_out():
    import extraction as ex
    assert "check the units" in ex.extraction("espresso", 18, 38, 1.4)["tds_warning"]
    assert "tds_warning" not in ex.extraction("espresso", 18, 38, 9.5)


def test_tds_flows_through_to_the_brew(brewd):
    import sim
    bid = brewd.save_brew("2026-12-03T08:00:00+00:00", sim.run_session("espresso")[1])
    assert "extraction" not in asyncio.run(brewd.get_brew(bid, curve_points=0))
    asyncio.run(brewd.annotate_brew(bid, dose_g=18, tds=9.4))
    e = asyncio.run(brewd.get_brew(bid, curve_points=0))["extraction"]
    assert e["ey_pct"] == pytest.approx(19.8, abs=0.3) and e["ey_band"] == "in"
    assert e["beverage_basis"] == "espresso yield, weighed in the cup"
    assert asyncio.run(brewd.list_brews())[0]["extraction"]["ey_pct"] == e["ey_pct"]
    st = asyncio.run(brewd.brew_stats())["extraction"]
    assert st["measured_brews"] == 1 and st["ey_bands"] == {"in": 1}


def test_weighed_beverage_replaces_the_retention_estimate(brewd):
    import sim
    asyncio.run(brewd.arm_brew(method="pourover", dose_g=15))
    bid = brewd.save_brew("2026-12-03T09:00:00+00:00", sim.run_session("v60")[1])
    asyncio.run(brewd.annotate_brew(bid, tds=1.38))
    est = asyncio.run(brewd.get_brew(bid, curve_points=0))["extraction"]
    assert "estimated" in est["beverage_basis"]
    asyncio.run(brewd.annotate_brew(bid, beverage_g=228))
    exact = asyncio.run(brewd.get_brew(bid, curve_points=0))["extraction"]
    assert exact["beverage_g"] == 228 and exact["beverage_basis"] == "weighed in the cup"
    assert exact["ey_pct"] > est["ey_pct"]          # less water left behind than assumed


# ------------------------------------------------------------------ dial-in advisor

def _brew(i, **kw):
    d = {"id": i, "started_local": "x", "method": "pourover", "dose_g": 15}
    d.update(kw)
    return d


def test_dial_in_prefers_measured_ey_over_taste():
    import dialin
    # notes say bitter, but the refractometer says under-extracted — EY wins
    rows = [_brew(i, grind_setting="7.2", tasting_notes="bitter and harsh",
                  extraction={"ey_pct": 16.5, "ey_band": "under", "tds_pct": 1.3, "tds_band": "in"})
            for i in (3, 2)]
    out = dialin.suggest(rows, "pourover")
    g = next(s for s in out["suggestions"] if s["change"] == "grind")
    assert g["direction"] == "finer" and g["confidence"] == "high"
    assert g["from"] == "7.2" and g["try"] == "7"
    assert "EY 16.5%" in out["basis"][0]


def test_dial_in_falls_back_to_tasting_notes():
    import dialin
    out = dialin.suggest([_brew(3, grind_setting="7.2", tasting_notes="sour, thin, lemony"),
                          _brew(2, grind_setting="7.2", tasting_notes="sharp and watery")], "pourover")
    g = next(s for s in out["suggestions"] if s["change"] == "grind")
    assert g["direction"] == "finer" and g["confidence"] == "medium"
    assert "no TDS logged" in g["why"]
    assert any("refractometer" in m for m in out["to_sharpen_this"])


def test_dial_in_says_nothing_when_ey_is_on_target():
    import dialin
    rows = [_brew(i, grind_setting="7.2",
                  extraction={"ey_pct": 20.1, "ey_band": "in", "tds_pct": 1.3, "tds_band": "in"})
            for i in (3, 2)]
    assert dialin.suggest(rows, "pourover")["suggestions"][0]["change"] == "nothing"


def test_strength_is_a_ratio_change_never_a_grind_change():
    import dialin
    rows = [_brew(i, grind_setting="7.2",
                  extraction={"ey_pct": 20.0, "ey_band": "in", "tds_pct": 1.05, "tds_band": "under"})
            for i in (3, 2)]
    out = dialin.suggest(rows, "pourover")
    ratio = next(s for s in out["suggestions"] if s["change"] == "ratio")
    assert ratio["direction"] == "less water" and "not extraction" in ratio["why"]
    assert not any(s["change"] == "grind" for s in out["suggestions"])


def test_dial_in_uses_the_users_own_grind_step():
    import dialin
    rows = [_brew(3, grind_setting="7.5", extraction={"ey_pct": 16.0, "ey_band": "under",
                                                      "tds_pct": 1.3, "tds_band": "in"}),
            _brew(2, grind_setting="8.0")]
    g = next(s for s in dialin.suggest(rows, "pourover")["suggestions"] if s["change"] == "grind")
    assert g["step"] == 0.5 and g["try"] == "7"          # 0.5 is the move they actually make
    assert dialin.taste_signal(None) == 0
    assert dialin._num("18 clicks") == 18 and dialin._num("coarse") is None


def test_dial_in_flags_an_uncontrolled_comparison():
    import dialin
    rows = [_brew(3, grind_setting="7.0", dose_g=15, water_temp_c=94,
                  tasting_notes="sour", ratio="1:16.67"),
            _brew(2, grind_setting="8.0", dose_g=18, water_temp_c=90,
                  tasting_notes="sour", ratio="1:14.00")]
    out = dialin.suggest(rows, "pourover")
    assert set(out["varied"]) == {"grind", "dose_g", "temp_c", "ratio"}
    assert "controlled comparison" in out["caveat"]


def test_dial_in_resolves_conflicting_signals():
    import dialin
    # a 19 s shot is a high-confidence "finer"; the notes say bitter, i.e. "coarser"
    rows = [_brew(i, method="espresso", grind_setting="3.0", tasting_notes="bitter, harsh",
                  metrics={"shot_time_s": 19.0}) for i in (3, 2)]
    out = dialin.suggest(rows, "espresso")
    grinds = [s for s in out["suggestions"] if s["change"] == "grind"]
    assert len(grinds) == 1 and grinds[0]["direction"] == "finer"
    assert "signals disagree" in out["conflict"]


def test_dial_in_on_an_empty_log():
    import dialin
    assert dialin.suggest([])["n_brews"] == 0


def test_suggest_dial_in_end_to_end(brewd):
    import sim
    asyncio.run(brewd.arm_brew(method="pourover", bean="Kenya", grind_setting="7.2", dose_g=15))
    bid = brewd.save_brew("2026-12-04T08:00:00+00:00", sim.run_session("v60")[1])
    asyncio.run(brewd.annotate_brew(bid, tds=1.05, rating=2, tasting_notes="sour and thin"))
    out = asyncio.run(brewd.suggest_dial_in(bean="Kenya"))
    assert out["n_brews"] == 1 and out["filter"] == {"bean": "Kenya", "days": 90}
    assert next(s for s in out["suggestions"] if s["change"] == "grind")["direction"] == "finer"
    assert "error" in asyncio.run(brewd.suggest_dial_in(method="cold brew"))


# ------------------------------------------------------------------ espresso flow stability

def test_flow_stability_separates_a_clean_shot_from_a_channelling_one():
    import math
    import phases as ph
    import sim
    clean = ph.derive(sim.run_session("espresso")[1])[2]
    assert clean["flow_cv"] < ph.CHANNEL_CV and "flow_unstable" not in clean

    pts, w = [], 0.0
    for i in range(380):                      # same yield and time, but the flow wanders
        t = i / 10
        if t < 7:
            pts.append([t, 0.0, 0.0])
        else:
            rate = 1.3 + 1.1 * math.sin(t * 2.0)
            w += rate * 0.1
            pts.append([round(t, 1), round(w, 2), max(rate, 0.0)])
    wobbly = ph.derive(pts)[2]
    assert wobbly["flow_unstable"] and wobbly["flow_cv"] > 2 * clean["flow_cv"]
    # a pour-over never gets espresso-only metrics
    assert "flow_cv" not in ph.derive(sim.run_session("v60")[1])[2]


def test_derive_matches_classify_plus_analyze():
    import phases as ph
    import sim
    for kind in ("espresso", "v60", "aeropress"):
        s = sim.run_session(kind)[1]
        m, phs, mets = ph.derive(s)
        assert m == ph.classify(s)
        assert (phs, mets) == ph.analyze(s, m)


# ------------------------------------------------------------------ deletes

def test_delete_recipe_keeps_the_brews_that_used_it(brewd):
    import sim
    asyncio.run(brewd.save_recipe("v60", "pourover", dose_g=15, water_g=250))
    asyncio.run(brewd.arm_brew(recipe="v60"))
    bid = brewd.save_brew("2026-12-05T08:00:00+00:00", sim.run_session("v60")[1])

    refused = asyncio.run(brewd.delete_recipe("v60"))
    assert refused["brews_affected"] == 1 and "force=True" in refused["error"]
    assert asyncio.run(brewd.delete_recipe("v60", force=True))["brews_unlinked"] == [bid]

    b = asyncio.run(brewd.get_brew(bid, curve_points=0))
    assert "recipe" not in b and "adherence" not in b and b["final_weight_g"] > 200
    assert asyncio.run(brewd.list_recipes()) == []
    assert "error" in asyncio.run(brewd.delete_recipe("v60"))


def test_delete_library_item_clears_references(brewd):
    import sim
    asyncio.run(brewd.arm_brew(bean="Kenya Kiambu", grinder="Timemore 64S"))
    bid = brewd.save_brew("2026-12-05T09:00:00+00:00", sim.run_session("v60")[1])
    assert asyncio.run(brewd.get_brew(bid, curve_points=0))["bean"] == "Kenya Kiambu"

    refused = asyncio.run(brewd.delete_library_item("bean", "kenya kiambu"))
    assert refused["references"] == {"bean_id": {"brews": 1}}
    assert asyncio.run(brewd.delete_library_item("bean", "kenya kiambu", force=True))["deleted"]

    b = asyncio.run(brewd.get_brew(bid, curve_points=0))
    assert "bean" not in b and b["grinder"] == "Timemore 64S"      # only the bean went
    assert asyncio.run(brewd.list_library())["beans"] == []
    assert "error" in asyncio.run(brewd.delete_library_item("roaster", "x"))
    assert "error" in asyncio.run(brewd.delete_library_item("bean", "nope"))


def test_migration_adds_beverage_g_to_an_existing_db(tmp_path, monkeypatch):
    """A Pi already running brewd has a brews table without beverage_g; init() must add it."""
    import db
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "old.db"))
    con = db.connect()
    con.executescript(db.SCHEMA.replace(" beverage_g REAL,", ""))
    con.commit(); con.close()
    assert "beverage_g" not in {r["name"] for r in db.connect().execute("PRAGMA table_info(brews)")}
    db.init()
    assert "beverage_g" in {r["name"] for r in db.connect().execute("PRAGMA table_info(brews)")}
    db.init()                                   # idempotent


def test_a_normal_v60_is_not_told_to_change_anything(brewd):
    """Regression: drawdown as recorded is mostly "when did you press stop", so a textbook cone
    brew must not be read as a choked bed. A rule that fires on every V60 is worse than none."""
    import sim
    asyncio.run(brewd.arm_brew(method="pourover", bean="Kenya", grind_setting="7.2", dose_g=15))
    bid = brewd.save_brew("2026-12-06T08:00:00+00:00", sim.run_session("v60")[1])
    asyncio.run(brewd.annotate_brew(bid, tds=1.38, rating=4, tasting_notes="sweet, balanced"))
    out = asyncio.run(brewd.suggest_dial_in(bean="Kenya"))
    assert out["recent"][0]["drawdown_s"] > 60                  # a long tail, and that's fine
    assert [s["change"] for s in out["suggestions"]] == ["nothing"]


# ------------------------------------------------------------------ retention sweep

def _age(con, table, days, name=None):
    """Back-date rows so the sweep sees them as old."""
    from datetime import datetime, timedelta, timezone
    when = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    if name:
        con.execute(f"UPDATE {table} SET created_at = ? WHERE lower(name) = lower(?)", (when, name))
    else:
        con.execute(f"UPDATE {table} SET created_at = ?", (when,))


def test_sweep_drops_typos_but_keeps_what_a_brew_uses(brewd):
    import db
    import retention
    import sim
    asyncio.run(brewd.arm_brew(bean="Kenya Kiambu", grinder="Timemore 64S"))
    brewd.save_brew("2026-12-06T08:00:00+00:00", sim.run_session("v60")[1])
    with db.tx() as con:                       # three typos nothing references
        for n in ("Kenya Kiamu", "Kenya Kiambo", "Kenia Kiambu"):
            db.resolve(con, "beans", n)
        _age(con, "beans", 40)
        _age(con, "gear", 40)
        r = retention.sweep(con, 15)
    assert r["would_remove"] == {"beans": 3} and r["applied"] is False
    assert sorted(r["swept"]["beans"]) == ["Kenia Kiambu", "Kenya Kiambo", "Kenya Kiamu"]

    with db.tx() as con:
        assert retention.sweep(con, 15, apply=True)["removed"] == {"beans": 3}
    lib = asyncio.run(brewd.list_library())
    assert [b["name"] for b in lib["beans"]] == ["Kenya Kiambu"]     # the brewed one survives
    assert [g["name"] for g in lib["gear"]] == ["Timemore 64S"]      # referenced, so kept
    assert asyncio.run(brewd.get_brew(curve_points=0))["bean"] == "Kenya Kiambu"


def test_sweep_respects_the_retention_window(brewd):
    import db
    import retention
    with db.tx() as con:
        db.resolve(con, "beans", "Fresh Typo")
        db.resolve(con, "beans", "Old Typo")
        _age(con, "beans", 40, "Old Typo")
        _age(con, "beans", 14, "Fresh Typo")           # one day inside the window
        assert retention.sweep(con, 15)["swept"] == {"beans": ["Old Typo"]}
        assert retention.sweep(con, 90)["total"] == 0  # nothing is old enough for 90 days


def test_sweep_never_touches_details_someone_typed(brewd):
    import db
    import retention
    asyncio.run(brewd.save_library_item("water", "Measured Water",
                                        {"gh_ppm": 50, "kh_ppm": 20, "notes": "from a test kit"}))
    asyncio.run(brewd.save_library_item("bean", "Bare Bean"))
    asyncio.run(brewd.save_recipe("unused", "pourover", dose_g=15))
    with db.tx() as con:
        for t in ("beans", "waters", "recipes"):
            _age(con, t, 40)
        r = retention.sweep(con, 15, apply=True)
    assert r["removed"] == {"beans": 1}                            # only the bare one
    assert [w["name"] for w in asyncio.run(brewd.list_library())["waters"]] == ["Measured Water"]
    assert r["needs_a_decision"]["waters"][0]["detail"]["notes"] == "from a test kit"
    assert r["needs_a_decision"]["recipes"][0]["slug"] == "unused"  # recipes are never swept
    assert asyncio.run(brewd.list_recipes())[0]["slug"] == "unused"
    assert "delete_recipe" in r["note"]


def test_sweep_keeps_gear_a_recipe_points_at(brewd):
    import db
    import retention
    asyncio.run(brewd.save_recipe("v60", "pourover", brewer="Hario V60", grinder="Timemore 64S"))
    with db.tx() as con:
        db.resolve(con, "gear", "Stray Dripper", kind="brewer")
        _age(con, "gear", 40)
        r = retention.sweep(con, 15, apply=True)
    assert r["swept"] == {"gear": ["Stray Dripper"]}
    assert sorted(g["name"] for g in asyncio.run(brewd.list_library())["gear"]) == \
        ["Hario V60", "Timemore 64S"]


def test_sweep_clears_an_expired_arm_and_leaves_a_live_one(brewd):
    import db
    import retention
    asyncio.run(brewd.arm_brew(bean="Kenya", expires_min=20))
    with db.tx() as con:
        assert retention.sweep(con, 15)["would_remove"].get("expired_armed") is None
        con.execute("UPDATE armed SET expires_at = '2020-01-01T00:00:00+00:00'")
        assert retention.sweep(con, 15, apply=True)["removed"]["expired_armed"] == 1
        assert con.execute("SELECT count(*) c FROM armed").fetchone()["c"] == 0


def test_sweep_collects_samples_whose_brew_vanished(brewd):
    """Cascade needs foreign_keys = ON; this is the net under a row that got through without it."""
    import db
    import retention
    import sim
    bid = brewd.save_brew("2026-12-06T08:00:00+00:00", sim.run_session("espresso")[1])
    con = db.connect()                              # no PRAGMA foreign_keys -> no cascade
    con.execute("DELETE FROM brews WHERE id = ?", (bid,))
    con.commit(); con.close()
    with db.tx() as con:
        assert con.execute("SELECT count(*) c FROM samples").fetchone()["c"] > 100
        r = retention.sweep(con, 15, apply=True)
        assert r["removed"]["orphan_samples"] > 100 and r["removed"]["orphan_phases"] == 2
        assert con.execute("SELECT count(*) c FROM samples").fetchone()["c"] == 0


def test_undated_rows_are_left_alone(brewd):
    """A NULL created_at means an unknown age; the migration dates everything, so guessing here
    would only ever delete something for the wrong reason."""
    import db
    import retention
    with db.tx() as con:
        db.resolve(con, "beans", "Undated")
        con.execute("UPDATE beans SET created_at = NULL")
        assert retention.sweep(con, 15, apply=True)["total"] == 0
        assert con.execute("SELECT count(*) c FROM beans").fetchone()["c"] == 1


def test_cleanup_storage_tool_previews_before_deleting(brewd):
    import db
    with db.tx() as con:
        db.resolve(con, "beans", "Typo")
        _age(con, "beans", 40)
    preview = asyncio.run(brewd.cleanup_storage())
    assert preview["applied"] is False and preview["would_remove"] == {"beans": 1}
    assert asyncio.run(brewd.list_library())["beans"]           # still there after a preview
    assert asyncio.run(brewd.cleanup_storage(apply=True))["removed"] == {"beans": 1}
    assert asyncio.run(brewd.list_library())["beans"] == []
    assert "error" in asyncio.run(brewd.cleanup_storage(days=0))


def test_recipes_keep_their_age_when_edited(brewd):
    """Otherwise a recipe tweaked every fortnight would never be old enough to report."""
    import db
    asyncio.run(brewd.save_recipe("v60", "pourover", dose_g=15))
    first = db.connect().execute("SELECT created_at FROM recipes").fetchone()["created_at"]
    asyncio.run(brewd.save_recipe("v60", "pourover", dose_g=16))
    r = db.connect().execute("SELECT dose_g, created_at FROM recipes").fetchone()
    assert r["dose_g"] == 16 and r["created_at"] == first


def test_migration_dates_existing_rows_rather_than_back_dating_them(tmp_path, monkeypatch):
    """The risk on upgrade: a library built up over months looks ancient and gets swept on the
    first run. Pre-existing rows must get a full retention window instead."""
    import db
    import retention
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "old.db"))
    con = db.connect()
    con.executescript(db.SCHEMA.replace(", created_at TEXT", "").replace(",\n  created_at TEXT", ""))
    con.execute("INSERT INTO beans (name) VALUES ('Bean From Before')")
    con.commit(); con.close()
    assert "created_at" not in {r["name"] for r in db.connect().execute("PRAGMA table_info(beans)")}

    db.init()
    with db.tx() as c:
        assert retention.sweep(c, 15)["total"] == 0            # not swept on the first run
        assert c.execute("SELECT created_at FROM beans").fetchone()["created_at"] is not None


def _ago(brewd, days):
    return (brewd.now() - brewd.timedelta(days=days)).isoformat(timespec="seconds")


def test_wrapped_counts_only_validated_brews_in_the_window(brewd):
    import db
    import sim
    v60 = sim.run_session("v60")[1]
    good = [brewd.save_brew(_ago(brewd, d), v60) for d in (1, 2, 3, 10)]
    spiked = brewd.save_brew(_ago(brewd, 4), sim.with_spike(v60, 150))
    empty = brewd.save_brew(_ago(brewd, 5), [[t / 10, 0.1, 0] for t in range(100)])
    brewd.save_brew(_ago(brewd, 60), v60)                      # outside 1m, inside 3m
    asyncio.run(brewd.annotate_brew(good[0], bean="Kiambu", rating=4))
    asyncio.run(brewd.annotate_brew(good[1], bean="Kiambu", rating=5, dose_g=15))
    with db.tx() as con:                                       # a curve that went missing
        con.execute("DELETE FROM samples WHERE brew_id = ?", (good[3],))

    w = asyncio.run(brewd.brew_wrapped("1m"))
    assert w["validation"]["checked"] == 6
    assert w["validation"]["excluded"] == {"no_curve": [good[3]], "unresolved_spikes": [spiked],
                                           "nothing_brewed": [empty]}
    assert w["brews"] == 3 and w["longest_streak_days"] == 3
    assert w["favourites"]["bean"] == [("Kiambu", 2)]
    assert w["best_brew"]["id"] == good[1] and w["avg_rating"] == 4.5
    assert w["coffee_g"] == 15 and w["coverage"] == {"dose": 1, "rating": 2, "tds": 0, "ey": 0}
    assert asyncio.run(brewd.brew_wrapped("3m"))["validation"]["checked"] == 7


def test_wrapped_rederives_stale_metrics_before_reporting(brewd):
    import db
    import sim
    bid = brewd.save_brew(_ago(brewd, 1), sim.run_session("v60")[1])
    with db.tx() as con:
        con.execute("UPDATE brews SET detector_version = 1, metrics = NULL WHERE id = ?", (bid,))
    w = asyncio.run(brewd.brew_wrapped("1y"))
    assert w["validation"]["reprocessed"] == [bid] and w["brews"] == 1
    assert asyncio.run(brewd.brew_wrapped("1y"))["validation"]["reprocessed"] == []


def test_wrapped_on_an_empty_log(brewd):
    w = asyncio.run(brewd.brew_wrapped("3m"))
    assert w["brews"] == 0 and w["validation"] == {"checked": 0, "excluded": {}, "reprocessed": []}


def test_wrapped_judges_a_brew_by_its_peak_not_its_last_samples():
    import wrapped as wr
    lifted = {"id": 1, "final_weight_g": 0.0, "metrics": {"yield_g": 0.0}}    # cup off before stop
    assert wr.problem(lifted, peak_g=38.0, failed=set()) is None
    assert wr.problem(lifted, peak_g=0.3, failed=set()) == "nothing_brewed"
    assert wr.problem(lifted, peak_g=None, failed=set()) == "no_curve"
    assert wr.problem(lifted, peak_g=38.0, failed={1}) == "reprocess_failed"
    w = wr.summarize([{**lifted, "started_at": "2026-12-01T08:00:00+00:00"}], {1: 38.0}, set())
    assert w["brews"] == 1 and w["brewed_g"] == 38


def test_wrapped_peak_ignores_a_cleaned_spike_on_an_empty_scale(brewd):
    import sim
    tap = sim.with_spike([[t / 10, 0.1, 0] for t in range(100)], 5)
    bid = brewd.save_brew(_ago(brewd, 1), tap)
    asyncio.run(brewd.clean_brew(bid, auto=True))
    assert asyncio.run(brewd.brew_wrapped("1m"))["validation"]["excluded"] == {"nothing_brewed": [bid]}


def test_wrapped_ey_skips_implausible_tds_and_coverage_counts_raw_tds(brewd):
    import sim
    v60 = sim.run_session("v60")[1]
    ok, typo, no_dose = (brewd.save_brew(_ago(brewd, d), v60) for d in (1, 2, 3))
    asyncio.run(brewd.annotate_brew(ok, dose_g=15, tds=1.38))
    asyncio.run(brewd.annotate_brew(typo, dose_g=15, tds=138))          # meant 1.38
    asyncio.run(brewd.annotate_brew(no_dose, tds=1.4))                  # no dose -> no EY
    w = asyncio.run(brewd.brew_wrapped("1m"))
    ey = asyncio.run(brewd.get_brew(ok, curve_points=0))["extraction"]["ey_pct"]
    assert w["avg_ey_pct"] == ey
    assert w["coverage"]["tds"] == 3 and w["coverage"]["ey"] == 1


def test_wrapped_survives_a_brew_that_fails_to_rederive(brewd, monkeypatch):
    import db
    import sim
    v60 = sim.run_session("v60")[1]
    bad, fine = brewd.save_brew(_ago(brewd, 1), v60), brewd.save_brew(_ago(brewd, 2), v60)
    with db.tx() as con:
        con.execute("UPDATE brews SET detector_version = 1")
    real = brewd.reprocess
    monkeypatch.setattr(brewd, "reprocess", lambda i=None: (_ for _ in ()).throw(ValueError("bad curve"))
                        if i == bad else real(i))
    w = asyncio.run(brewd.brew_wrapped("1m"))
    assert w["validation"]["excluded"] == {"reprocess_failed": [bad]}
    assert w["validation"]["reprocessed"] == [fine] and w["brews"] == 1
