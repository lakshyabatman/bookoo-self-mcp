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


# ------------------------------------------------------------- regressions from the #1 review

def test_gear_no_column_can_reference_is_never_swept(brewd):
    """The schema has only grinder_id and brewer_id, so a machine / basket / filter is
    unreferenced by construction. Sweeping it deleted an espresso machine 15 days after it was
    registered. A typo'd grinder must still go, or the sweep stops doing its job."""
    import db
    import retention
    with db.tx() as con:
        for name, kind in (("Linea Mini", "machine"), ("VST 18g Basket", "basket"),
                           ("Abaca Filter", "filter"), ("Spare Thing", "other"),
                           ("Typo Grindr", "grinder"), ("Old Dripper", "brewer")):
            db.resolve(con, "gear", name, kind=kind)
        db.resolve(con, "gear", "Added By Hand")          # no kind: a deliberate save_library_item
        _age(con, "gear", 40)
        r = retention.sweep(con, 15, apply=True)
    assert r["removed"] == {"gear": 2}
    assert sorted(r["swept"]["gear"]) == ["Old Dripper", "Typo Grindr"]
    kept = {g["name"]: g for g in r["needs_a_decision"]["gear"]}
    assert sorted(kept) == ["Abaca Filter", "Added By Hand", "Linea Mini", "Spare Thing",
                            "VST 18g Basket"]
    assert "can never stop looking unreferenced" in kept["Linea Mini"]["why_kept"]
    assert sorted(g["name"] for g in asyncio.run(brewd.list_library())["gear"]) == \
        ["Abaca Filter", "Added By Hand", "Linea Mini", "Spare Thing", "VST 18g Basket"]


def test_out_of_band_tds_yields_no_extraction_at_all():
    """An espresso typed as 1.4 instead of 14 computes to ~3% EY. Warning and carrying on meant a
    verdict and a brew_stats average presented a typo as a measurement."""
    import extraction as ex
    e = ex.extraction("espresso", 18, 38, 1.4)
    assert "tds_warning" in e and "check the units" in e["tds_warning"]
    for absent in ("ey_pct", "ey_band", "verdict"):
        assert absent not in e, absent
    assert ex.extraction("espresso", 18, 38, 9.5)["ey_pct"] == pytest.approx(20.06, abs=0.01)
    assert ex.extraction("pourover", 15, 250, 1.38)["ey_pct"] == pytest.approx(20.24, abs=0.01)


def test_out_of_band_tds_stays_out_of_brew_stats(brewd):
    import sim
    bid = brewd.save_brew("2026-12-06T08:00:00+00:00", sim.run_session("espresso")[1])
    asyncio.run(brewd.annotate_brew(bid, dose_g=18, tds=1.4))     # meant 14
    assert "extraction" not in asyncio.run(brewd.brew_stats())
    b = asyncio.run(brewd.get_brew(bid, curve_points=0))
    assert "verdict" not in b["extraction"] and "tds_warning" in b["extraction"]


def test_cleanup_cli_honours_the_off_switch(tmp_path, monkeypatch):
    """--cleanup used max(1, RETAIN_DAYS), so the setting documented as "off" swept with a
    one-day window. Runs the real CLI: the bug lived in __main__, which no in-process call
    reaches."""
    import subprocess
    import sys
    from datetime import datetime, timedelta, timezone

    import db
    dbp = tmp_path / "cli.db"
    monkeypatch.setattr(db, "DB_PATH", str(dbp))
    db.init()
    with db.tx() as con:
        db.resolve(con, "beans", "Bean From Two Days Ago")
        con.execute("UPDATE beans SET created_at = ?",
                    ((datetime.now(timezone.utc) - timedelta(days=2)).isoformat(timespec="seconds"),))

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    def run(*args, days_env="0"):
        return subprocess.run([sys.executable, "brewd.py", "--cleanup", *args], cwd=root, text=True,
                              capture_output=True,
                              env={**os.environ, "BREWD_DB": str(dbp),
                                   "BREWD_RETENTION_DAYS": days_env})

    off = run("--apply")
    assert off.returncode == 1 and "retention is disabled" in off.stderr
    with db.tx() as con:                                   # the two-day-old bean is still there
        assert con.execute("SELECT count(*) c FROM beans").fetchone()["c"] == 1

    # An explicit window still works with the nightly sweep off. 30 days keeps a 2-day-old row
    # (the window is a minimum age, not a maximum); 1 day reaches it.
    assert run("--days", "30", "--apply").returncode == 0
    with db.tx() as con:
        assert con.execute("SELECT count(*) c FROM beans").fetchone()["c"] == 1
    assert run("--days", "1", "--apply").returncode == 0
    with db.tx() as con:
        assert con.execute("SELECT count(*) c FROM beans").fetchone()["c"] == 0


def test_cleanup_storage_default_survives_retention_being_off(brewd, monkeypatch):
    """days=RETAIN_DAYS in the signature bound at import, so with the sweep off every default
    call errored, advising the user to set the value they had already set."""
    import retention
    monkeypatch.setattr(brewd, "RETAIN_DAYS", 0)
    r = asyncio.run(brewd.cleanup_storage())
    assert r["applied"] is False and r["retain_days"] == retention.RETAIN_DAYS
    assert "error" not in r
    assert "error" in asyncio.run(brewd.cleanup_storage(days=0))


def test_a_bad_retention_value_cannot_stop_the_service_booting():
    """brewd.env ships with other keys deliberately blank, so blank here is an idiom users copy.
    int('') raised at import, before logging existed to say why."""
    import retention
    from brewd import _retention_days
    assert _retention_days(None) == (retention.RETAIN_DAYS, None)
    assert _retention_days("") == (retention.RETAIN_DAYS, None)
    assert _retention_days("  ") == (retention.RETAIN_DAYS, None)
    assert _retention_days("30") == (30, None)
    assert _retention_days("-5") == (0, None)                 # clamped, i.e. off
    days, complaint = _retention_days("fifteen")
    assert days == retention.RETAIN_DAYS and "not a number" in complaint
