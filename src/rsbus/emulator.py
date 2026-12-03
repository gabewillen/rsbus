"""Capture-driven, fail-closed RSBus device emulator.

This module is deliberately separate from the protocol state machines in
``app.py``.  It is a small harness for testing hypotheses against an isolated
thermostat: by default it receives and logs frames but never transmits.  A
profile can add exact or masked request/response rules and periodic status
frames.  Transmission requires the explicit ``send_enabled`` gate.

The profile format is intentionally wire-oriented because the real furnace
message table is not known yet::

    {
      "responses": [{
        "match": {"arbitration_id": "0x0c200900", "data": "e07f0010"},
        "send": {"arbitration_id": "0x0c200840", "data": "e07f0000008000"}
      }],
      "periodic": [{
        "arbitration_id": "0x0c200840", "data": "e07f0000008000",
        "period_s": 60
      }]
    }

``data_mask`` may be supplied with a match to wildcard individual bytes.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

import can


def _int(value: Any) -> int:
    if isinstance(value, int):
        return value
    return int(str(value), 0)


def _bytes(value: Any) -> bytes:
    if isinstance(value, list):
        return bytes(int(item, 0) if isinstance(item, str) else item for item in value)
    text = str(value).replace(" ", "").replace(":", "")
    return bytes.fromhex(text)


@dataclass(frozen=True)
class FramePattern:
    arbitration_id: int
    data: bytes | None = None
    data_mask: bytes | None = None

    def matches(self, message: can.Message) -> bool:
        if message.arbitration_id != self.arbitration_id:
            return False
        if self.data is None:
            return True
        actual = bytes(message.data)
        if len(actual) != len(self.data):
            return False
        if self.data_mask is None:
            return actual == self.data
        if len(self.data_mask) != len(self.data):
            raise ValueError("data_mask must have the same length as data")
        return all((a & mask) == (expected & mask)
                   for a, expected, mask in zip(actual, self.data, self.data_mask))


@dataclass(frozen=True)
class OutboundFrame:
    arbitration_id: int
    data: bytes
    delay_s: float = 0.0

    def message(self) -> can.Message:
        return can.Message(arbitration_id=self.arbitration_id, data=self.data,
                           is_extended_id=True)


@dataclass(frozen=True)
class ResponseRule:
    match: FramePattern
    sends: tuple[OutboundFrame, ...]
    cooldown_s: float = 0.0


@dataclass(frozen=True)
class PeriodicFrame:
    frame: OutboundFrame
    period_s: float
    initial_delay_s: float = 0.0


@dataclass(frozen=True)
class EmulatorProfile:
    startup: tuple[OutboundFrame, ...] = ()
    responses: tuple[ResponseRule, ...] = ()
    periodic: tuple[PeriodicFrame, ...] = ()

    @classmethod
    def from_json(cls, path: str | Path) -> "EmulatorProfile":
        raw = json.loads(Path(path).read_text())
        startup = tuple(_outbound(item) for item in raw.get("startup", []))
        responses = []
        for item in raw.get("responses", []):
            match_raw = item["match"]
            pattern = FramePattern(
                arbitration_id=_int(match_raw["arbitration_id"]),
                data=_bytes(match_raw["data"]) if "data" in match_raw else None,
                data_mask=_bytes(match_raw["data_mask"])
                if "data_mask" in match_raw else None,
            )
            sends = item.get("send", [])
            if isinstance(sends, dict):
                sends = [sends]
            responses.append(ResponseRule(
                pattern,
                tuple(_outbound(s) for s in sends),
                cooldown_s=float(item.get("cooldown_s", 0.0)),
            ))

        periodic = []
        for item in raw.get("periodic", []):
            periodic.append(PeriodicFrame(
                frame=_outbound(item),
                period_s=float(item["period_s"]),
                initial_delay_s=float(item.get("initial_delay_s", 0.0)),
            ))
        return cls(startup, tuple(responses), tuple(periodic))


def _outbound(raw: dict[str, Any]) -> OutboundFrame:
    return OutboundFrame(
        arbitration_id=_int(raw["arbitration_id"]),
        data=_bytes(raw.get("data", "")),
        delay_s=float(raw.get("delay_s", 0.0)),
    )


class FurnaceEmulator:
    """Run a profile against one isolated CAN segment.

    ``send_enabled=False`` is the default and is also the mode used by the
    first stage of reverse engineering.  In that mode the emulator prints
    what it *would* transmit but never calls ``bus.send``.
    """

    def __init__(self, bus: can.BusABC, profile: EmulatorProfile,
                 *, send_enabled: bool = False, output: TextIO | None = None):
        self.bus = bus
        self.profile = profile
        self.send_enabled = send_enabled
        self.output = output or sys.stdout
        self.rx_count = 0
        self.tx_count = 0
        self._stopping = asyncio.Event()
        self._last_response: dict[int, float] = {}

    def _print(self, line: str) -> None:
        print(line, file=self.output, flush=True)

    async def emit(self, frame: OutboundFrame, *, reason: str) -> None:
        if frame.delay_s:
            await asyncio.sleep(frame.delay_s)
        message = frame.message()
        prefix = "TX" if self.send_enabled else "DRY-TX"
        self._print(f"[{prefix}] {reason} id={message.arbitration_id:#010x} "
                    f"data={bytes(message.data).hex()}")
        if self.send_enabled:
            await asyncio.to_thread(self.bus.send, message)
            self.tx_count += 1

    async def process(self, message: can.Message) -> None:
        self.rx_count += 1
        self._print(f"[RX] id={message.arbitration_id:#010x} "
                    f"data={bytes(message.data).hex()}")
        now = time.monotonic()
        for index, rule in enumerate(self.profile.responses):
            if rule.match.matches(message):
                last = self._last_response.get(index, float("-inf"))
                if now - last < rule.cooldown_s:
                    continue
                self._last_response[index] = now
                for frame in rule.sends:
                    await self.emit(frame, reason="response")

    async def _periodic(self, item: PeriodicFrame) -> None:
        if item.initial_delay_s:
            await asyncio.sleep(item.initial_delay_s)
        while not self._stopping.is_set():
            await self.emit(item.frame, reason="periodic")
            try:
                await asyncio.wait_for(self._stopping.wait(), item.period_s)
            except asyncio.TimeoutError:
                pass

    async def run(self, duration_s: float = 0.0) -> None:
        for frame in self.profile.startup:
            await self.emit(frame, reason="startup")
        periodic_tasks = [asyncio.create_task(self._periodic(item))
                          for item in self.profile.periodic]
        start = time.monotonic()
        try:
            while not self._stopping.is_set():
                if duration_s and time.monotonic() - start >= duration_s:
                    break
                try:
                    message = await asyncio.to_thread(self.bus.recv, 0.1)
                except can.CanError as exc:
                    self._print(f"[CAN-ERROR] {exc}")
                    break
                if message is not None:
                    await self.process(message)
        finally:
            self._stopping.set()
            for task in periodic_tasks:
                task.cancel()
            for task in periodic_tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    async def stop(self) -> None:
        self._stopping.set()
