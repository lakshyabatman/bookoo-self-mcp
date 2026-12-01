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


def test_aeropress_press_detected(brewd):
    import sim
    bid = brewd.save_brew("2026-12-01T10:10:00+00:00", sim.run_session("aeropress")[1])
    m = asyncio.run(brewd.get_brew(bid, curve_points=0))["metrics"]
    assert m["press_start_s"] == pytest.approx(90, abs=1)
    assert m["press_s"] == pytest.approx(30, abs=2)
    assert m["press_peak_force_g"] > 50
