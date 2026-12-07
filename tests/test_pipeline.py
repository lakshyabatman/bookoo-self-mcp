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
