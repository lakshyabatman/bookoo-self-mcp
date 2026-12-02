"""Synthetic 10 Hz curves for espresso / V60 / AeroPress, fed through the real Session + save path."""
import random, sys, time, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import bookoo_proto as bk
import scale as sc

def curve(kind):
    pts, w = [], 0.0
    def add(t, w, f): pts.append((round(t, 1), round(max(w, 0) + random.uniform(-0.05, 0.05), 2), f))
    if kind == "espresso":                       # 7 s preinfusion, then ~1.3 g/s to 38 g at ~36 s
        for i in range(0, 380):
            t = i / 10; f = 0 if t < 7 else 1.3
            w = 0 if t < 7 else min(38.0, (t - 7) * 1.3); add(t, w, f)
    elif kind == "v60":                          # bloom 50g@0, pours to 150@45, 250@75, drawdown to 190 s
        plan = [(0, 10, 50), (45, 15, 150), (78, 15, 250)]
        for i in range(0, 1900):
            t = i / 10; f = 0.0
            for st, dur, to in plan:
                if st <= t < st + dur:
                    prev = [p for p in plan if p[0] < st]; base = prev[-1][2] if prev else 0
                    w = base + (to - base) * (t - st) / dur; f = (to - base) / dur
            add(t, w, f)
    elif kind == "aeropress":                    # 200g in 15s, steep to 90s, press 90-120 s (+~8 kg force)
        for i in range(0, 1300):
            t = i / 10; f = 0.0
            if t < 15: w = t / 15 * 200; f = 13.3
            elif t < 90: w = 200
            elif t < 120: w = 200 + min(1, (t - 90) / 3) * 80 - (t - 90) * 0.5
            else: w = 200 + 0.5
            add(t, w, f)
    return pts

def with_spike(samples, at_s, g=25.0, dur_s=0.6):
    """Knock the scale or swirl the brewer: the weight jumps for a moment, then returns."""
    return [[t, round(w + g, 2) if at_s <= t <= at_s + dur_s else w, f] for t, w, f in samples]


def run_session(kind):
    sc.STALL_S, sc.SETTLE_S = 0.05, 0.05
    s = sc.Session()
    def rd(t_ms, w, f): return bk.Reading(t_ms=t_ms, weight_g=w, flow_gps=f, battery_pct=60, smoothing=True)
    s.feed(rd(0, 0, 0))                          # timer at 0 before start
    for t, w, f in curve(kind):
        s.feed(rd(int(t * 1000), w, f))
    last = curve(kind)[-1]
    for _ in range(4):                           # timer frozen -> stop
        s.feed(rd(int(last[0] * 1000), last[1], 0)); time.sleep(0.03)
    time.sleep(0.06)
    assert s.finished(), kind
    return s.started_at, s.samples
