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



def _shot():
    """30 s espresso: dripping from 6 s, 36 g in the cup by 26 s, held until the timer stops."""
    return [[i / 10, max(0.0, min(36.0, (i / 10 - 6) * 1.8)), 1.8] for i in range(300)]


def test_espresso_yield_survives_lifting_the_cup_before_the_timer_stops(brewd):
    lifted = _shot() + [[30 + i / 10, -250.0, 0] for i in range(50)]   # cup tared on, then lifted
    bid = brewd.save_brew("2026-12-01T10:00:00+00:00", lifted)         # not armed: auto-detected
    asyncio.run(brewd.annotate_brew(bid, dose_g=18))
    b = asyncio.run(brewd.get_brew(bid, curve_points=0))
    assert b["method"] == "espresso"
    assert b["metrics"]["yield_g"] == 36 and b["final_weight_g"] == 36 and b["ratio"] == "1:2.00"


def test_a_lift_to_the_tare_level_is_cut_but_a_press_is_not():
    import phases as ph
    import sim
    shot = _shot()
    assert ph.before_lift(shot + [[30 + i / 10, 0.1, 0] for i in range(30)]) == shot
    assert ph.before_lift(shot) == shot
    press = sim.run_session("aeropress")[1]
    assert ph.before_lift(press) == press and ph.classify(press) == "aeropress"


def test_a_drip_after_the_lift_or_a_squeeze_on_the_cup_does_not_move_the_yield():
    import phases as ph
    tail = [[30 + i / 10, -250.0, 0] for i in range(50)]
    tail[30][1] = 4.0                                        # a drip onto the tared spot
    squeezed = _shot()
    squeezed[-1][1] = 45.0                                   # gripping the cup to lift it
    assert ph.final_weight(_shot() + tail) == 36 and ph.classify(_shot() + tail) == "espresso"
    assert ph.final_weight(squeezed + tail) == 36


def test_a_smoothed_lift_and_drips_after_it_do_not_move_the_yield():
    import phases as ph
    lift = [[30.0, w, 0] for w in (25.0, 12.0, 4.0)]           # the scale smoothing the lift
    smoothed = _shot() + lift + [[30 + i / 10, 0.3, 0] for i in range(30)]
    assert ph.final_weight(smoothed) == 36
    drips = _shot() + [[30 + i / 10, 1.5 + i * 0.03, 0] for i in range(50)]   # 1.5 -> 3 g on the platform
    assert ph.final_weight(drips) == 36 and ph.classify(drips) == "espresso"


def test_what_happens_at_the_lift_is_not_a_knock_and_a_press_then_lift_keeps_its_press():
    import phases as ph
    import sim
    squeezed = _shot()
    squeezed[-1][1] = 45.0
    assert ph.suspects(squeezed + [[30 + i / 10, -250.0, 0] for i in range(50)]) == []
    press = [list(x) for x in sim.curve("aeropress")[:1250]]              # pressed, then lifted
    fall = [[125.0, 200 - i * 40, 0] for i in range(1, 12)]              # smoothed, down to -240
    assert ph.classify(press + fall) == "aeropress"
    assert ph.analyze(press + fall, "aeropress")[1]["total_water_g"] == pytest.approx(200, abs=5)
