"""Bookoo Themis BLE protocol (per BooKooCode/OpenSource, bookoo_mini_scale/protocols.md
plus bookoo_ultra_scale/protocols.md — the Ultra has extra opcodes the Mini lacks).

Service 0x0FFE
  0xFF11  notify  20-byte status packet (~10 Hz)
  0xFF12  write   6-byte commands; also notifies auto-timer events (03 0D ...)

All packets: last byte = XOR of every preceding byte.
Note: weight and timer are 24-bit big-endian. pybookoo/aiobookoo read only 16 bits,
which wraps at 655.35 g / 65.5 s — fine for espresso, wrong for pour-over.

There is no command to change the working mode (weight / flow / ratio): neither spec
defines one and the status packet has no mode field, so it can't even be read back.
Mode is selected with the physical button only — don't go looking for an opcode.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict

SERVICE_UUID = "00000ffe-0000-1000-8000-00805f9b34fb"
WEIGHT_CHAR = "0000ff11-0000-1000-8000-00805f9b34fb"
COMMAND_CHAR = "0000ff12-0000-1000-8000-00805f9b34fb"
NAME_PREFIX = "BOOKOO"


def xor(data: bytes) -> int:
    c = 0
    for b in data:
        c ^= b
    return c


def _cmd(op: int, d2: int = 0, d3: int = 0) -> bytes:
    body = bytes([0x03, 0x0A, op, d2, d3])
    return body + bytes([xor(body)])


TARE = _cmd(0x01)
START_TIMER = _cmd(0x04)
STOP_TIMER = _cmd(0x05)
RESET_TIMER = _cmd(0x06)
TARE_AND_START = _cmd(0x07)


def set_beep(level: int) -> bytes:          # 0 = off .. 5
    return _cmd(0x02, 0, max(0, min(5, level)))


def set_auto_off(minutes: int) -> bytes:    # 5..30
    return _cmd(0x03, 0, max(5, min(30, minutes)))


def set_flow_smoothing(on: bool) -> bytes:
    return _cmd(0x08, 1 if on else 0, 0)


def set_dose(grams: float) -> bytes:
    """Powder weight, so the scale can show a live ratio. Ultra only, firmware V4.0.0+."""
    tenths = max(1, min(9999, int(round(grams * 10))))      # spec range 0.1 .. 999.9 g
    return _cmd(0x0D, tenths >> 8, tenths & 0xFF)


def _sign(b: int) -> int:
    return -1 if b == 0x2D else 1           # '-' / '+'


@dataclass
class Reading:
    t_ms: int          # scale timer, ms
    weight_g: float
    flow_gps: float
    battery_pct: int
    smoothing: bool

    def as_dict(self) -> dict:
        return asdict(self)


def parse_status(p: bytes) -> Reading | None:
    """Parse a 0xFF11 notification. Returns None if not a valid status packet."""
    if len(p) != 20 or p[0] != 0x03 or p[1] != 0x0B or xor(p[:-1]) != p[-1]:
        return None
    return Reading(
        t_ms=int.from_bytes(p[2:5], "big"),
        weight_g=_sign(p[6]) * int.from_bytes(p[7:10], "big") / 100,
        flow_gps=_sign(p[10]) * int.from_bytes(p[11:13], "big") / 100,
        battery_pct=p[13],
        smoothing=bool(p[17]),
    )


def parse_event(p: bytes) -> str | None:
    """Parse a 0xFF12 notification: 'timer_start' / 'timer_stop' / None."""
    if len(p) >= 3 and p[0] == 0x03 and p[1] == 0x0D:
        return {0x01: "timer_start", 0x00: "timer_stop"}.get(p[2])
    return None
