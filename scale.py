"""Keeps a BLE connection to the Bookoo scale, exposes live state + commands,
and hands each finished brew (a list of samples) to a callback."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Awaitable, Callable

import bookoo_proto as bk

log = logging.getLogger("scale")
STALL_S = 3.0      # timer frozen this long => brew over
SETTLE_S = 2.0     # keep logging after stop to catch drips / press release
MIN_BREW_S = 5.0   # ignore accidental timer taps


class Session:
    """Detects one brew from the stream of readings: timer start -> timer stop/reset/stall."""

    def __init__(self) -> None:
        self.started_at: str | None = None
        self.samples: list[list[float]] = []
        self.last_t = -1               # -1: don't treat an already-running timer as a new brew
        self.last_advance = 0.0
        self.stopping_since: float | None = None

    @property
    def active(self) -> bool:
        return self.started_at is not None

    def start(self) -> None:
        self.started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.samples, self.stopping_since = [], None
        self.last_advance = time.monotonic()
        log.info("brew started")

    def stop(self) -> None:
        if self.active and self.stopping_since is None:
            self.stopping_since = time.monotonic()

    def feed(self, r: bk.Reading) -> None:
        now = time.monotonic()
        if not self.active:
            if self.last_t == 0 and r.t_ms > 0:
                self.start()           # timer started: button, auto-start, or our command
            self.last_t = r.t_ms
            if not self.active:
                return
        if r.t_ms > self.last_t:
            self.last_advance = now
        elif r.t_ms == 0 and self.last_t > 0:
            self.stop()                # reset
        elif now - self.last_advance > STALL_S:
            self.stop()                # stopped
        self.last_t = r.t_ms
        if self.stopping_since is None:
            t = r.t_ms / 1000
        else:
            t = self.samples[-1][0] if self.samples else 0
        if not self.samples or t > self.samples[-1][0] or self.stopping_since is not None:
            self.samples.append([round(t, 2), r.weight_g, r.flow_gps])

    def finished(self) -> bool:
        return self.stopping_since is not None and time.monotonic() - self.stopping_since > SETTLE_S


class Scale:
    def __init__(self, on_brew: Callable[[str, list], Awaitable[None]], address: str | None = None):
        self.on_brew = on_brew
        self.address = address
        self.client = None
        self.latest: bk.Reading | None = None
        self.latest_at = 0.0
        self.session = Session()

    @property
    def connected(self) -> bool:
        return bool(self.client and self.client.is_connected)

    def status(self) -> dict:
        r = self.latest
        return {
            "connected": self.connected,
            "brewing": self.session.active,
            "weight_g": r.weight_g if r else None,
            "timer_s": r.t_ms / 1000 if r else None,
            "flow_gps": r.flow_gps if r else None,
            "battery_pct": r.battery_pct if r else None,
            "reading_age_s": round(time.monotonic() - self.latest_at, 1) if r else None,
        }

    async def send(self, *packets: bytes) -> None:
        if not self.connected:
            raise RuntimeError("scale not connected — is it switched on?")
        for p in packets:
            await self.client.write_gatt_char(bk.COMMAND_CHAR, p)
            await asyncio.sleep(0.3)

    def _on_status(self, _, data: bytearray) -> None:
        r = bk.parse_status(bytes(data))
        if r:
            self.latest, self.latest_at = r, time.monotonic()
            self.session.feed(r)

    def _on_event(self, _, data: bytearray) -> None:
        ev = bk.parse_event(bytes(data))
        if ev == "timer_start" and not self.session.active:
            self.session.start()
        elif ev == "timer_stop":
            self.session.stop()

    async def _finish(self) -> None:
        s = self.session
        self.session = Session()
        self.session.last_t = s.last_t if s.last_t > 0 else -1   # wait for reset before next brew
        if not s.samples or s.samples[-1][0] < MIN_BREW_S:
            log.info("discarding short session")
            return
        try:
            await self.on_brew(s.started_at, s.samples)
        except Exception:  # noqa: BLE001
            log.exception("saving brew failed")

    async def run(self) -> None:
        from bleak import BleakClient, BleakScanner   # imported here so tests run without BlueZ
        while True:
            try:
                dev = await BleakScanner.find_device_by_filter(
                    lambda d, ad: (d.name or ad.local_name or "").upper().startswith(bk.NAME_PREFIX)
                    and (not self.address or d.address.upper() == self.address.upper()),
                    timeout=15)
                if not dev:
                    continue                  # scale asleep; keep scanning
                log.info("connecting to %s (%s)", dev.name, dev.address)
                async with BleakClient(dev, timeout=20) as client:
                    self.client = client
                    self.session = Session()
                    await client.start_notify(bk.WEIGHT_CHAR, self._on_status)
                    await client.start_notify(bk.COMMAND_CHAR, self._on_event)
                    log.info("connected")
                    while client.is_connected:
                        await asyncio.sleep(0.25)
                        if self.session.finished():
                            await self._finish()
                    if self.session.active:          # scale switched off mid-brew
                        self.session.stopping_since = 0
                        await self._finish()
            except Exception as e:  # noqa: BLE001
                log.warning("ble: %s", e)
            finally:
                self.client = None
                log.info("disconnected")
            await asyncio.sleep(2)
