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
    import cloud
    monkeypatch.setattr(cloud, "_down_until", 0.0)           # no outage carried between tests
    monkeypatch.setattr(cloud, "_lock", asyncio.Lock())      # each test runs its own event loop
    monkeypatch.setattr(cloud, "_library_sent", {})
    monkeypatch.setattr(cloud, "_library", lambda: FakeLibrary())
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
    assert w["coffee_g"] == 15 and w["coverage"] == {"dose": 1, "rating": 2, "tds": 0}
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


def test_wrapped_ignores_a_knock_the_spike_detector_cannot_see(brewd):
    import phases as ph
    import sim
    tap = [[t / 10, 0.1, 0] for t in range(100)]
    knocked = sim.with_spike(tap, 9.6, g=40)                 # in the last 0.5 s: no window after it
    assert ph.suspects(knocked) == []
    bid = brewd.save_brew(_ago(brewd, 1), knocked)
    assert asyncio.run(brewd.brew_wrapped("1m"))["validation"]["excluded"] == {"nothing_brewed": [bid]}


def test_wrapped_peak_ignores_a_cleaned_spike_on_an_empty_scale(brewd):
    import sim
    tap = sim.with_spike([[t / 10, 0.1, 0] for t in range(100)], 5)
    bid = brewd.save_brew(_ago(brewd, 1), tap)
    asyncio.run(brewd.clean_brew(bid, auto=True))
    assert asyncio.run(brewd.brew_wrapped("1m"))["validation"]["excluded"] == {"nothing_brewed": [bid]}


def test_wrapped_coverage_counts_tds_readings(brewd):
    import sim
    v60 = sim.run_session("v60")[1]
    ids = [brewd.save_brew(_ago(brewd, d), v60) for d in (1, 2, 3)]
    for i in ids[:2]:
        asyncio.run(brewd.annotate_brew(i, tds=1.38))
    assert asyncio.run(brewd.brew_wrapped("1m"))["coverage"]["tds"] == 2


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


def test_wrapped_counts_a_shot_whose_cup_was_lifted_before_the_timer_stopped(brewd):
    lifted = _shot() + [[30 + i / 10, -250.0, 0] for i in range(50)]   # cup tared on, then lifted
    bid = brewd.save_brew(_ago(brewd, 1), lifted)
    w = asyncio.run(brewd.brew_wrapped("1m"))
    assert w["brews"] == 1 and w["brewed_g"] == 36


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


def test_brew_document_is_self_contained(brewd):
    import json
    import cloud
    import db
    import sim
    asyncio.run(brewd.arm_brew(method="pourover", bean="Test Bean", grinder="Test Grinder", dose_g=15))
    started = "2026-12-02T09:00:00+00:00"
    bid = brewd.save_brew(started, sim.with_spike(sim.run_session("v60")[1], 150))
    asyncio.run(brewd.clean_brew(bid, auto=True))
    asyncio.run(brewd.annotate_brew(bid, rating=4))
    with db.tx() as con:
        doc = cloud.brew_document(con, started)
        n_raw = con.execute("SELECT count(*) FROM samples WHERE brew_id = ?", (bid,)).fetchone()[0]
        n_phases = con.execute("SELECT count(*) FROM phases WHERE brew_id = ?", (bid,)).fetchone()[0]
        assert cloud.brew_document(con, "2020-01-01T00:00:00+00:00") is None
    assert doc["_id"] == started and doc["brew_id"] == bid and doc["schema_version"] == 1
    assert doc["bean"] == "Test Bean" and doc["grinder"] == "Test Grinder" and doc["rating"] == 4
    assert [k for k in doc if k.endswith("_id") and k not in ("_id", "brew_id")] == [] and "id" not in doc
    assert "recipe" not in doc                                   # empty fields are left out
    assert doc["params"]["excluded_ranges"] and isinstance(doc["metrics"], dict)
    assert len(doc["phases"]) == n_phases and "brew_id" not in doc["phases"][0]
    # raw curve, spike included: the exclusion lives in params, as in SQLite
    assert {len(v) for v in doc["samples"].values()} == {n_raw}
    assert doc["samples"]["t_ms"] == sorted(doc["samples"]["t_ms"])
    json.dumps(doc)                                              # plain types only



class FakeBrews:
    """Stands in for the DocumentDB collection."""
    def __init__(self):
        self.docs = {}

    def replace_one(self, flt, doc, upsert):
        assert upsert
        self.docs[flt["_id"]] = doc

    def delete_one(self, flt):
        self.docs.pop(flt["_id"], None)


class SearchableBrews(FakeBrews):
    def find(self, flt):
        hits = [d for k, d in self.docs.items() if all((k if f == "_id" else d.get(f)) == v
                                                         for f, v in flt.items())]

        class Cursor(list):
            def sort(self, key, direction):
                return Cursor(sorted(self, key=lambda d: d[key], reverse=direction < 0))

            def limit(self, n):
                return self[:n]
        return Cursor(hits)


class FakeLibrary:
    def __init__(self, docs=None):
        self.docs = {} if docs is None else docs

    def bulk_write(self, ops, ordered=True):
        for op in ops:
            self.docs[op._filter["_id"]] = op._doc


async def _settle():
    import cloud
    await asyncio.gather(*cloud._tasks)


def test_cloud_copy_follows_save_edit_and_delete(brewd, monkeypatch):
    import cloud
    import sim
    fake = FakeBrews()
    monkeypatch.setattr(cloud, "URL", "mongodb://test")
    monkeypatch.setattr(cloud, "_collection", lambda: fake)
    started = "2026-12-02T09:00:00+00:00"

    async def flow():
        await brewd.on_brew(started, sim.with_spike(sim.run_session("v60")[1], 150))
        await _settle()
        doc = fake.docs[started]
        assert doc["brew_id"] and doc["synced_at"] and "params" not in doc
        await brewd.annotate_brew(doc["brew_id"], rating=5)
        await _settle()
        assert fake.docs[started]["rating"] == 5
        await brewd.clean_brew(doc["brew_id"], auto=True)
        await _settle()
        assert fake.docs[started]["params"]["excluded_ranges"]
        await brewd.delete_brew(doc["brew_id"])
        await _settle()
        assert started not in fake.docs

    asyncio.run(flow())


def test_cloud_failure_never_breaks_saving(brewd, monkeypatch, caplog):
    import cloud
    import db
    import sim

    def offline():
        raise ConnectionError("no route to host")
    monkeypatch.setattr(cloud, "URL", "mongodb://test")
    monkeypatch.setattr(cloud, "_collection", offline)
    started = "2026-12-02T09:00:00+00:00"

    async def flow():
        await brewd.on_brew(started, sim.run_session("espresso")[1])
        await _settle()
    asyncio.run(flow())
    assert db.connect().execute("SELECT count(*) FROM brews WHERE started_at = ?", (started,)).fetchone()[0] == 1
    assert "cloud copy of brew" in caplog.text


def test_no_cloud_url_pushes_nothing(brewd, monkeypatch):
    import cloud
    import sim
    monkeypatch.setattr(cloud, "URL", "")
    monkeypatch.setattr(cloud, "_collection", lambda: pytest.fail("cloud used without a URL"))

    async def flow():
        await brewd.on_brew("2026-12-02T09:00:00+00:00", sim.run_session("espresso")[1])
        assert not cloud._tasks
    asyncio.run(flow())


def test_wrapped_pushes_the_brews_it_rederives(brewd, monkeypatch):
    import cloud
    import db
    import sim
    from datetime import datetime, timedelta, timezone
    fake = FakeBrews()
    monkeypatch.setattr(cloud, "URL", "mongodb://test")
    monkeypatch.setattr(cloud, "_collection", lambda: fake)
    started = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    bid = brewd.save_brew(started, sim.run_session("v60")[1])          # saved without a push
    with db.tx() as con:
        con.execute("UPDATE brews SET detector_version = 0 WHERE id = ?", (bid,))

    async def flow():
        out = await brewd.brew_wrapped("1m")
        await _settle()
        assert out["validation"]["reprocessed"] == [bid]
    asyncio.run(flow())
    assert fake.docs[started]["detector_version"] == brewd.ph.DETECTOR_VERSION


@pytest.mark.parametrize("error", ["ServerSelectionTimeoutError", "ConfigurationError"])
def test_offline_cloud_is_skipped_not_waited_on(brewd, monkeypatch, error):
    import pymongo.errors
    import cloud
    calls = []

    def offline(started_at):
        calls.append(started_at)
        raise getattr(pymongo.errors, error)("no route to host / DNS lookup failed")
    monkeypatch.setattr(cloud, "URL", "mongodb://test")
    monkeypatch.setattr(cloud, "_sync", offline)

    async def flow():
        cloud.push("a"); cloud.push("a"); cloud.push("b")         # the repeat is merged
        await _settle()
    asyncio.run(flow())
    assert calls == ["a"]                                          # "b" skipped, not timed out


def test_one_bad_document_does_not_stop_the_rest(brewd, monkeypatch):
    import cloud
    calls = []

    def bad_then_fine(started_at):
        calls.append(started_at)
        if started_at == "a":
            raise ValueError("document too large")
    monkeypatch.setattr(cloud, "URL", "mongodb://test")
    monkeypatch.setattr(cloud, "_sync", bad_then_fine)

    async def flow():
        cloud.push("a"); cloud.push("b")
        await _settle()
    asyncio.run(flow())
    assert calls == ["a", "b"]


def test_synced_flag_tracks_the_cloud_copy(brewd, monkeypatch):
    import cloud
    import db
    import sim
    fake = FakeBrews()
    monkeypatch.setattr(cloud, "URL", "mongodb://test")
    monkeypatch.setattr(cloud, "_collection", lambda: fake)
    started = "2026-12-02T09:00:00+00:00"

    async def flow():
        await brewd.on_brew(started, sim.run_session("v60")[1])
        await _settle()
        b = await brewd.get_brew(curve_points=0)
        assert b["cloud_synced_at"] == fake.docs[started]["synced_at"]
        assert "cloud_synced_at" not in fake.docs[started]        # local bookkeeping only
        assert (await brewd.list_brews())[0]["cloud_synced_at"]
        brewd.reprocess(b["id"])                                  # a change with no push...
        assert (await brewd.get_brew(curve_points=0))["cloud_synced_at"] is None   # ...shows
        await brewd.annotate_brew(b["id"], rating=3)
        await _settle()
        assert (await brewd.get_brew(curve_points=0))["cloud_synced_at"]
        monkeypatch.setattr(cloud, "URL", "")
        assert "cloud_synced_at" not in await brewd.get_brew(curve_points=0)
    asyncio.run(flow())


def test_a_change_during_upload_leaves_the_brew_unsynced(brewd, monkeypatch):
    import cloud
    import db
    import sim
    started = "2026-12-02T09:00:00+00:00"
    bid = brewd.save_brew(started, sim.run_session("v60")[1])

    class EditedMidUpload(FakeBrews):
        def replace_one(self, flt, doc, upsert):
            super().replace_one(flt, doc, upsert)
            with db.tx() as con:                                   # an annotate lands meanwhile
                con.execute("UPDATE brews SET rating = 2 WHERE id = ?", (bid,))
    monkeypatch.setattr(cloud, "_collection", lambda: EditedMidUpload())
    cloud._sync(started)
    with db.tx() as con:
        assert con.execute("SELECT cloud_synced_at FROM brews WHERE id = ?", (bid,)).fetchone()[0] is None


def test_init_adds_the_synced_column_to_old_databases(tmp_path, monkeypatch):
    import sqlite3
    import db
    path = str(tmp_path / "old.db")
    con = sqlite3.connect(path)
    con.executescript(db.SCHEMA.replace(",\n  cloud_synced_at TEXT)", ")"))
    con.execute("INSERT INTO brews (started_at) VALUES ('2026-01-01T00:00:00+00:00')")
    assert "cloud_synced_at" not in {r[1] for r in con.execute("PRAGMA table_info(brews)")}
    con.commit(); con.close()
    monkeypatch.setattr(db, "DB_PATH", path)
    db.init(); db.init()                                           # idempotent across restarts
    r = db.connect().execute("SELECT cloud_synced_at FROM brews").fetchone()
    assert r["cloud_synced_at"] is None


def test_only_outages_pause_pushes():
    import pymongo.errors as pe
    import cloud
    assert cloud._unreachable(pe.ServerSelectionTimeoutError("x"))
    assert cloud._unreachable(pe.ConfigurationError("DNS query name does not exist"))
    assert not cloud._unreachable(pe.InvalidURI("bad password characters"))
    assert not cloud._unreachable(ModuleNotFoundError("pymongo"))
    assert not cloud._unreachable(ValueError("document too large"))


def test_sync_to_cloud_uploads_what_is_unsynced(brewd, monkeypatch):
    import cloud
    import sim
    fake = FakeBrews()
    for i in range(3):                                            # saved before the cloud was set up
        brewd.save_brew(f"2026-12-0{i + 1}T09:00:00+00:00", sim.run_session("espresso")[1])
    assert "error" in asyncio.run(brewd.sync_to_cloud())          # cloud off
    monkeypatch.setattr(cloud, "URL", "mongodb://test")
    monkeypatch.setattr(cloud, "_collection", lambda: fake)

    async def flow():
        r = await brewd.sync_to_cloud(limit=2)
        assert r == {"library_synced": 0, "synced": 2, "failed": [], "remaining": 1}
        assert sorted(fake.docs) == ["2026-12-01T09:00:00+00:00", "2026-12-02T09:00:00+00:00"]
        assert (await brewd.sync_to_cloud())["remaining"] == 0
    asyncio.run(flow())


def test_sync_to_cloud_stops_when_offline(brewd, monkeypatch):
    import pymongo.errors
    import cloud
    import sim
    calls = []

    def offline(started_at):
        calls.append(started_at)
        raise pymongo.errors.ServerSelectionTimeoutError("no route to host")
    for i in range(3):
        brewd.save_brew(f"2026-12-0{i + 1}T09:00:00+00:00", sim.run_session("espresso")[1])
    monkeypatch.setattr(cloud, "URL", "mongodb://test")
    monkeypatch.setattr(cloud, "_sync", offline)
    r = asyncio.run(brewd.sync_to_cloud())
    assert len(calls) == 1 and r["synced"] == 0 and r["remaining"] == 3
    assert "ServerSelectionTimeoutError" in r["failed"][0]["error"]


def test_get_brew_falls_back_to_the_cloud_copy(brewd, monkeypatch):
    import cloud
    import sim

    fake = SearchableBrews()
    monkeypatch.setattr(cloud, "URL", "mongodb://test")
    monkeypatch.setattr(cloud, "_collection", lambda: fake)
    started = "2026-12-02T09:00:00+00:00"

    async def flow():
        await brewd.on_brew(started, sim.with_spike(sim.run_session("v60")[1], 150))
        await _settle()
        bid = (await brewd.get_brew(curve_points=0))["id"]
        await brewd.clean_brew(bid, auto=True)
        await _settle()
        local = await brewd.get_brew(bid)
        kept = dict(fake.docs[started])
        await brewd.delete_brew(bid)                     # gone locally and, here, from the cloud
        await _settle()
        assert (await brewd.get_brew(bid)) == {"error": "no such brew"}
        fake.docs[started] = kept                        # a cloud copy outlives the local brew
        remote = await brewd.get_brew(bid)
        assert remote["source"] == "cloud" and remote["former_id"] == bid and "id" not in remote
        assert remote["synced_at"] and "cloud_synced_at" not in remote
        for k in ("method", "metrics", "phases", "excluded_ranges", "curve", "started_local"):
            assert remote[k] == local[k], k
        assert "suspects" not in remote                  # exclusions applied as on the Pi
    asyncio.run(flow())


def test_get_brew_cloud_lookup_failure_is_reported(brewd, monkeypatch):
    import cloud

    def offline():
        raise ConnectionError("no route to host")
    monkeypatch.setattr(cloud, "URL", "mongodb://test")
    monkeypatch.setattr(cloud, "_collection", offline)
    r = asyncio.run(brewd.get_brew(999))
    assert "cloud lookup failed" in r["error"]
    fake = SearchableBrews()
    fake.docs["2026-12-01T09:00:00+00:00"] = {"brew_id": 999}       # edited by hand: no samples
    monkeypatch.setattr(cloud, "_collection", lambda: fake)
    assert "cloud lookup failed" in asyncio.run(brewd.get_brew(999))["error"]
    monkeypatch.setattr(cloud, "URL", "")
    assert asyncio.run(brewd.get_brew(999)) == {"error": "no such brew"}


def test_cloud_fallback_asks_when_an_id_was_reused(brewd, monkeypatch):
    import cloud
    import sim
    fake = SearchableBrews()
    monkeypatch.setattr(cloud, "URL", "mongodb://test")
    monkeypatch.setattr(cloud, "_collection", lambda: fake)

    async def flow():
        for started in ("2026-12-01T09:00:00+00:00", "2026-12-02T09:00:00+00:00"):
            await brewd.on_brew(started, sim.run_session("espresso")[1])
            await _settle()
            bid = (await brewd.get_brew(curve_points=0))["id"]
            kept = dict(fake.docs[started])
            await brewd.delete_brew(bid)               # the next brew reuses the freed id
            await _settle()
            fake.docs[started] = kept                  # but the cloud copy outlived it
        r = await brewd.get_brew(bid)
        assert [c["started_at"] for c in r["candidates"]] == ["2026-12-02T09:00:00+00:00",
                                                              "2026-12-01T09:00:00+00:00"]
        picked = await brewd.get_brew(started_at="2026-12-01T09:00:00+00:00", curve_points=0)
        assert picked["source"] == "cloud" and picked["started_at"] == "2026-12-01T09:00:00+00:00"
    asyncio.run(flow())


def test_library_goes_to_the_cloud_when_it_changes(brewd, monkeypatch):
    import cloud
    lib = FakeLibrary()
    monkeypatch.setattr(cloud, "URL", "mongodb://test")
    monkeypatch.setattr(cloud, "_collection", lambda: FakeBrews())
    monkeypatch.setattr(cloud, "_library", lambda: lib)
    sent = []
    real = cloud._sync_library
    monkeypatch.setattr(cloud, "_sync_library", lambda: sent.append(real()) or sent[-1])

    async def flow():
        await brewd.save_recipe("v60", "pourover", dose_g=15, water_g=250, brewer="V60 NEO",
                                grinder="Timemore 64S", steps=[{"kind": "bloom", "at_s": 0, "to_g": 50}])
        await _settle()
        assert sent == [3]                                       # recipe + the two gear it named
        r = lib.docs["recipe:v60"]
        assert r["kind"] == "recipe" and r["brewer"] == "V60 NEO" and r["steps"][0]["to_g"] == 50
        assert not any(k.endswith("_id") for k in r if k != "_id") and r["synced_at"]
        assert lib.docs["gear:Timemore 64S"]["gear_kind"] == "grinder"
        await brewd.save_library_item("bean", "Kenya Kiambu", {"origin": "Kenya"})
        await _settle()
        assert sent[-1] == 1 and lib.docs["bean:Kenya Kiambu"]["origin"] == "Kenya"
        await brewd.save_library_item("bean", "Kenya Kiambu", {"origin": "Kenya"})   # no change
        await _settle()
        assert sent[-1] == 0                                     # nothing re-sent
    asyncio.run(flow())


def test_brewing_with_a_new_bean_backs_it_up(brewd, monkeypatch):
    import cloud
    import sim
    lib = FakeLibrary()
    monkeypatch.setattr(cloud, "URL", "mongodb://test")
    monkeypatch.setattr(cloud, "_collection", lambda: FakeBrews())
    monkeypatch.setattr(cloud, "_library", lambda: lib)

    async def flow():
        await brewd.arm_brew(method="espresso", bean="Brand New Bean")
        await brewd.on_brew("2026-12-02T09:00:00+00:00", sim.run_session("espresso")[1])
        await _settle()
    asyncio.run(flow())
    assert "bean:Brand New Bean" in lib.docs


def test_a_rejected_library_item_does_not_block_the_rest(brewd, monkeypatch):
    import cloud
    import sim
    from pymongo.errors import BulkWriteError

    class Rejects(FakeLibrary):
        def bulk_write(self, ops, ordered):
            assert not ordered
            ok = [op for op in ops if op._filter["_id"] != "bean:Bad"]
            super().bulk_write(ok)
            if len(ok) < len(ops):
                i = next(i for i, op in enumerate(ops) if op._filter["_id"] == "bean:Bad")
                raise BulkWriteError({"writeErrors": [{"index": i, "errmsg": "rejected"}]})
    lib = Rejects()
    brews = FakeBrews()
    monkeypatch.setattr(cloud, "URL", "mongodb://test")
    monkeypatch.setattr(cloud, "_collection", lambda: brews)
    monkeypatch.setattr(cloud, "_library", lambda: lib)
    brewd.save_brew("2026-12-02T09:00:00+00:00", sim.run_session("espresso")[1])

    async def flow():
        await brewd.save_library_item("bean", "Bad")
        await brewd.save_library_item("bean", "Good")
        await _settle()
        r = await brewd.sync_to_cloud()
        assert r["synced"] == 1 and r["failed"][0]["library"]       # brews still go up
    asyncio.run(flow())
    assert "bean:Good" in lib.docs and "bean:Bad" not in lib.docs
    assert "bean:Good" in cloud._library_sent and "bean:Bad" not in cloud._library_sent
