"""Direct Lennox RSBus furnace controller & interactive CLI (`rsbus control`).

Implements the wire-verified Subnet Controller subset required to drive an
SL280UHV furnace directly on an isolated CAN segment (e.g. ``can1``) without
the 49W95 thermostat:

- Periodic keepalive (`0x0C080000` heartbeat, `0x0C008000` clock, `0x0C200000` SC status)
- Automatic furnace assignment handshake (`0x0C706040`/`0x0C786040` -> `0x14620100` + `0x0C1AA800`)
- FIG. 15 service demand control (`0x0C220800` blower, `0x0C221800` heat,
  `0x0C224800` cool, `0x0C225800` humidifier)
- Furnace parameter writes (`0x070A1000` -> `0x06021000` ACK), including
  Continuous Fan CFM (`0x0013`, 450..2350 CFM)
- Level 1 Diagnostic Mode (`0x06081000`) with live decoded telemetry
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, TextIO

import can

from . import messages as m

DEFAULT_SC_DD = 0x00100001
DEFAULT_FURNACE_DD = 0x0033B7A6
LENNOX_EPOCH_OFFSET = 978_307_200  # 2001-01-01T00:00:00Z

SERVICE_ARB_IDS: dict[str, int] = {
    "blower": 0x0C220800,
    "heat": 0x0C221800,
    "cool": 0x0C224800,
    "humidifier": 0x0C225800,
}

SERVICE_STATUS_BITS: dict[str, int] = {
    "blower": 0x01,
    "heat": 0x02,
    "cool": 0x10,
    "humidifier": 0x80,
}

PARAM_CONTINUOUS_FAN_CFM = 0x0013
MIN_CFM = 450
MAX_CFM = 2350

HELP_TEXT = """Commands:
  blower <0-100>       Set blower/fan demand % (alias: fan)
  heat <0-100>         Set heating demand % (70=stage 1, 100=stage 2, 0=off)
  cool <0-100>         Set cooling demand % (67=stage 1, 100=stage 2, 0=off)
  humidifier <0-100>   Set humidifier demand % (alias: hum)
  cfm <450-2350>       Set furnace Continuous Fan CFM parameter (0x0013)
  diag on|off          Toggle Level 1 Diagnostics (live RPM/power/voltages)
  off                  Turn all active demands to 0%
  status               Show decoded furnace telemetry & active demands
  param <id> <hex>     Write raw furnace parameter (e.g. param 0x0013 0465)
  raw <id> <hex>       Send raw extended CAN frame
  watch on|off         Toggle live decoded RX frame logging
  help                 Show this help
  quit                 Turn off active demands and exit (alias: exit)"""


def build_demand_frame(service: str, pct: float, *, system_mode: int = 0x04) -> tuple[int, bytes]:
    if service not in SERVICE_ARB_IDS:
        raise ValueError(f"unknown service: {service}")
    if not (0.0 <= pct <= 100.0):
        raise ValueError("percentage must be between 0 and 100")
    raw_pct = int(round(pct * 2.0))
    return SERVICE_ARB_IDS[service], bytes([system_mode & 0xFF, raw_pct & 0xFF, 0, 0, 0])


def build_diag_mode_frame(furnace_dd: int, enabled: bool) -> tuple[int, bytes]:
    return 0x06081000, furnace_dd.to_bytes(4, "big") + bytes([0x80 if enabled else 0x00])


def build_param_write_frame(param_id: int, value: bytes, *, et: int = 0x0010) -> tuple[int, bytes]:
    body = et.to_bytes(2, "big") + param_id.to_bytes(2, "big") + value
    if len(body) > 7:
        raise ValueError("single-frame parameter write payload must be <= 7 bytes")
    return 0x070A1000, bytes([len(body)]) + body


def build_heartbeat_frame(sc_dd: int) -> tuple[int, bytes]:
    return 0x0C080000, sc_dd.to_bytes(4, "big")


def build_clock_frame(unix_ts: float | None = None) -> tuple[int, bytes]:
    now = time.time() if unix_ts is None else unix_ts
    epoch_s = max(0, int(now) - LENNOX_EPOCH_OFFSET) & 0xFFFFFFFF
    return 0x0C008000, epoch_s.to_bytes(4, "big") + bytes([0x80])


def build_sc_status_frame(demands: dict[str, float]) -> tuple[int, bytes]:
    mask = 0
    for svc, bit in SERVICE_STATUS_BITS.items():
        if demands.get(svc, 0.0) > 0.0:
            mask |= bit
    active = 0x01 if mask else 0x00
    return 0x0C200000, bytes([0x60, 0x7F, mask, active])


def build_assignment_frame(furnace_dd: int, *, flags: int = 0x18, et: int = 0x10) -> tuple[int, bytes]:
    return 0x14620100, furnace_dd.to_bytes(4, "big") + bytes([flags & 0xFF, et & 0xFF])


def build_change_state_frame(sc_dd: int, *, new_mode: int = 0x04, prev_mode: int = 0x01) -> tuple[int, bytes]:
    return 0x0C1AA800, sc_dd.to_bytes(4, "big") + bytes([0x80 | (new_mode & 0x7F), prev_mode & 0xFF])


@dataclass
class FurnaceState:
    furnace_dd: int = DEFAULT_FURNACE_DD
    demands: dict[str, float] = field(
        default_factory=lambda: {"blower": 0.0, "heat": 0.0, "cool": 0.0, "humidifier": 0.0}
    )
    diag_enabled: bool = False
    blower_cfm: int | None = None
    heating_rate_pct: float | None = None
    relay_flags: int | None = None
    blower_rpm: int | None = None
    blower_power_pct: float | None = None
    line_voltage_v: float | None = None
    vac_24_v: float | None = None
    igniter_voltage_v: float | None = None
    ignition: dict[str, Any] = field(default_factory=dict)
    active_alerts: set[int] = field(default_factory=set)
    last_param_ack: str | None = None
    rx_count: int = 0
    tx_count: int = 0

    def summary(self) -> str:
        active_demands = ", ".join(
            f"{k}={v:.1f}%" for k, v in self.demands.items() if v > 0.0
        ) or "all off"
        parts = [
            f"Furnace DD: 0x{self.furnace_dd:08X}  (RX={self.rx_count} TX={self.tx_count})",
            f"Demands:    {active_demands}  (diag={'on' if self.diag_enabled else 'off'})",
        ]
        if self.blower_cfm is not None:
            parts.append(
                f"Status:     CFM={self.blower_cfm}  HeatRate={self.heating_rate_pct:.1f}%  "
                f"Relays=0x{self.relay_flags:02X}"
            )
        if self.blower_rpm is not None:
            parts.append(f"Blower:     RPM={self.blower_rpm}  Power={self.blower_power_pct:.1f}%")
        if self.line_voltage_v is not None:
            parts.append(
                f"Voltages:   Line={self.line_voltage_v:.1f}V  24VAC={self.vac_24_v:.1f}V  "
                f"Igniter={self.igniter_voltage_v:.1f}V"
            )
        if self.ignition:
            active_flags = [
                k for k in (
                    "prepurge", "hsi_warmup", "trial_for_ignition",
                    "ignition_stabilization", "interpurge", "postpurge",
                    "gas_valve", "flame_sense", "high_pressure_switch", "low_pressure_switch",
                )
                if self.ignition.get(k)
            ]
            parts.append(
                f"Ignition:   flame={self.ignition['flame_current_ua']:.1f}uA  "
                f"recycles={self.ignition['recycle_count']}  active={','.join(active_flags) or 'idle'}"
            )
        if self.active_alerts:
            parts.append(f"Alerts:     {sorted(self.active_alerts)}")
        if self.last_param_ack:
            parts.append(f"Param ACK:  {self.last_param_ack}")
        return "\n".join(parts)


class FurnaceController:
    """Async controller speaking the confirmed Lennox RSBus subset to a furnace."""

    def __init__(
        self,
        bus: can.BusABC,
        *,
        sc_dd: int = DEFAULT_SC_DD,
        furnace_dd: int = DEFAULT_FURNACE_DD,
        keepalive_s: float = 30.0,
        system_mode: int = 0x04,
        watch: bool = False,
        out: TextIO | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.bus = bus
        self.sc_dd = sc_dd
        self.keepalive_s = keepalive_s
        self.system_mode = system_mode
        self.watch = watch
        self.out = out or sys.stdout
        self._clock = clock
        self.state = FurnaceState(furnace_dd=furnace_dd)
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []

    def send_frame(self, arb_id: int, data: bytes) -> None:
        msg = can.Message(arbitration_id=arb_id, data=data, is_extended_id=True)
        self.bus.send(msg)
        self.state.tx_count += 1

    def send_keepalive(self) -> None:
        self.send_frame(*build_heartbeat_frame(self.sc_dd))
        self.send_frame(*build_clock_frame(self._clock() if self._clock else None))
        self.send_frame(*build_sc_status_frame(self.state.demands))
        for svc, pct in self.state.demands.items():
            if pct > 0.0:
                self.send_frame(*build_demand_frame(svc, pct, system_mode=self.system_mode))

    def set_demand(self, service: str, pct: float) -> None:
        arb_id, data = build_demand_frame(service, pct, system_mode=self.system_mode)
        self.state.demands[service] = float(pct)
        self.send_frame(arb_id, data)
        self.send_frame(*build_sc_status_frame(self.state.demands))

    def all_off(self) -> None:
        for svc in list(self.state.demands):
            if self.state.demands[svc] > 0.0:
                self.set_demand(svc, 0.0)

    def set_diag(self, enabled: bool) -> None:
        self.state.diag_enabled = enabled
        self.send_frame(*build_diag_mode_frame(self.state.furnace_dd, enabled))

    def set_continuous_fan_cfm(self, cfm: int) -> None:
        if not (MIN_CFM <= cfm <= MAX_CFM):
            raise ValueError(f"CFM must be between {MIN_CFM} and {MAX_CFM}")
        self.write_param(PARAM_CONTINUOUS_FAN_CFM, cfm.to_bytes(2, "big"))

    def write_param(self, param_id: int, value: bytes) -> None:
        self.send_frame(*build_param_write_frame(param_id, value))

    def handle_rx(self, msg: can.Message) -> dict[str, Any]:
        self.state.rx_count += 1
        arb_id = int(msg.arbitration_id)
        data = bytes(msg.data)
        decoded = m.decode_msg(arb_id, data)

        # Auto-assign furnace if it broadcasts startup or poll reply
        if arb_id in (0x0C706040, 0x0C786040) and len(data) >= 4:
            self.state.furnace_dd = int.from_bytes(data[:4], "big")
            self.send_frame(*build_assignment_frame(self.state.furnace_dd))
            self.send_frame(*build_change_state_frame(self.sc_dd, new_mode=self.system_mode))

        if arb_id == 0x06021000:
            self.state.last_param_ack = data.hex().upper()

        obs = decoded.get("observed")
        if obs:
            kind = obs["kind"]
            if kind == "furnace_status":
                self.state.blower_cfm = obs["blower_cfm"]
                self.state.heating_rate_pct = obs["heating_rate_pct"]
                self.state.relay_flags = obs["relay_flags"]
            elif kind == "furnace_blower_diag":
                self.state.blower_rpm = obs["blower_rpm"]
                self.state.blower_power_pct = obs["blower_power_pct"]
            elif kind == "furnace_voltage_diag":
                self.state.line_voltage_v = obs["line_voltage_v"]
                self.state.vac_24_v = obs["vac_24_v"]
                self.state.igniter_voltage_v = obs["igniter_voltage_v"]
            elif kind == "furnace_ignition_diag":
                self.state.ignition = dict(obs)
            elif kind == "alarm":
                if obs["cleared"]:
                    self.state.active_alerts.discard(obs["alert_code"])
                else:
                    self.state.active_alerts.add(obs["alert_code"])

        if self.watch:
            print(f"[RX] {m.pretty_decode(decoded)}", file=self.out, flush=True)
        return decoded

    async def start(self) -> None:
        self._stop.clear()
        self.send_keepalive()
        self._tasks = [
            asyncio.create_task(self._rx_loop()),
            asyncio.create_task(self._keepalive_loop()),
        ]

    async def stop(self, *, keep_state: bool = False) -> None:
        self._stop.set()
        for task in self._tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._tasks.clear()
        if not keep_state:
            self.all_off()
            if self.state.diag_enabled:
                self.set_diag(False)

    async def _rx_loop(self) -> None:
        while True:
            msg = await asyncio.to_thread(self.bus.recv, 0.1)
            if msg is not None:
                self.handle_rx(msg)

    async def _keepalive_loop(self) -> None:
        while True:
            await asyncio.sleep(self.keepalive_s)
            self.send_keepalive()


def execute_command(ctrl: FurnaceController, line: str) -> tuple[bool, str]:
    """Execute one REPL command. Returns ``(keep_running, output_text)``."""
    tokens = line.strip().split()
    if not tokens:
        return True, ""
    cmd = tokens[0].lower()
    args = tokens[1:]

    if cmd in ("quit", "exit", "q"):
        return False, "Shutting down..."
    if cmd in ("help", "?"):
        return True, HELP_TEXT
    if cmd == "status":
        return True, ctrl.state.summary()
    if cmd == "off":
        ctrl.all_off()
        return True, "All demands set to 0%."

    aliases = {"fan": "blower", "hum": "humidifier"}
    svc = aliases.get(cmd, cmd)
    if svc in SERVICE_ARB_IDS:
        if len(args) != 1:
            return True, f"Usage: {cmd} <0-100>"
        try:
            pct = float(args[0])
            ctrl.set_demand(svc, pct)
        except ValueError as exc:
            return True, f"Error: {exc}"
        return True, f"Set {svc} demand to {pct:.1f}%."

    if cmd == "cfm":
        if len(args) != 1:
            return True, f"Usage: cfm <{MIN_CFM}-{MAX_CFM}>"
        try:
            cfm = int(args[0], 0)
            ctrl.set_continuous_fan_cfm(cfm)
        except ValueError as exc:
            return True, f"Error: {exc}"
        return True, f"Wrote Continuous Fan CFM (0x0013) = {cfm} CFM."

    if cmd == "diag":
        if len(args) != 1 or args[0].lower() not in ("on", "off"):
            return True, "Usage: diag on|off"
        enabled = args[0].lower() == "on"
        ctrl.set_diag(enabled)
        return True, f"Level 1 Diagnostics {'enabled' if enabled else 'disabled'}."

    if cmd == "watch":
        if len(args) != 1 or args[0].lower() not in ("on", "off"):
            return True, "Usage: watch on|off"
        ctrl.watch = args[0].lower() == "on"
        return True, f"Live RX watch {'enabled' if ctrl.watch else 'disabled'}."

    if cmd == "param":
        if len(args) != 2:
            return True, "Usage: param <id_hex> <data_hex>"
        try:
            pid = int(args[0], 0)
            val = bytes.fromhex(args[1])
            ctrl.write_param(pid, val)
        except ValueError as exc:
            return True, f"Error: {exc}"
        return True, f"Wrote param 0x{pid:04X} = {val.hex().upper()}."

    if cmd == "raw":
        if len(args) != 2:
            return True, "Usage: raw <arb_id_hex> <data_hex>"
        try:
            arb = int(args[0], 0)
            val = bytes.fromhex(args[1])
            ctrl.send_frame(arb, val)
        except ValueError as exc:
            return True, f"Error: {exc}"
        return True, f"Sent 0x{arb:08X}#{val.hex().upper()}."

    return True, f"Unknown command '{cmd}'. Type 'help' for commands."


async def run_control_session(
    ctrl: FurnaceController,
    *,
    blower: float | None = None,
    heat: float | None = None,
    cool: float | None = None,
    humidifier: float | None = None,
    cfm: int | None = None,
    diag: bool = False,
    hold: float = 0.0,
    keep_state: bool = False,
    input_fn: Callable[[str], str] = input,
    out: TextIO | None = None,
) -> int:
    stream = out or ctrl.out
    await ctrl.start()
    try:
        if diag:
            ctrl.set_diag(True)
        if cfm is not None:
            ctrl.set_continuous_fan_cfm(cfm)
        one_shot = False
        for svc, val in (
            ("blower", blower),
            ("heat", heat),
            ("cool", cool),
            ("humidifier", humidifier),
        ):
            if val is not None:
                ctrl.set_demand(svc, val)
                one_shot = True

        if one_shot or hold > 0.0 or cfm is not None:
            wait_s = hold if hold > 0.0 else 5.0
            await asyncio.sleep(wait_s)
            print(ctrl.state.summary(), file=stream, flush=True)
            return 0

        print("RSBus furnace controller ready. Type 'help' for commands.", file=stream, flush=True)
        while True:
            try:
                line = await asyncio.to_thread(input_fn, "rsbus> ")
            except EOFError:
                break
            keep_running, reply = execute_command(ctrl, line)
            if reply:
                print(reply, file=stream, flush=True)
            if not keep_running:
                break
    finally:
        await ctrl.stop(keep_state=keep_state)
    return 0
