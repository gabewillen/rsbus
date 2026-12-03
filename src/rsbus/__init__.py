"""rsbus — Lennox RSBus (Residential Serial Bus) protocol implementation.

CLI:
    rsbus monitor [--iface can0] [--learn PATH] [--jsonl PATH]
    rsbus node --role device|sc [--iface can0] [--dd 0x...] [--fast] ...

The models in src/rsbus implement the FIG. 12 device startup, the SC
coordinator election (FIG. 13A/13B/13C) and the FIG. 14 Equipment Type
assignment per `docs/rsbus-spec.pdf` (US 2010/0106322 A1), riding the
Waveshare 2-CH CAN HAT socketcan path (docs/REVERSE-ENGINEERING.md).

The separate `emulate` command is a capture-driven, fail-closed harness for
isolated thermostat experiments; it is not the generic participating-node
model used by `node`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time


def _monitor(args) -> int:
    import can

    from . import messages as m

    async def main() -> int:
        from .capture import BusStats, decode_frame

        # 'can*' names mean Linux socketcan; anything else rides python-can's
        # in-process 'virtual' backend, where args.iface is the channel name.
        if args.iface.startswith("can"):
            iface, channel = "socketcan", args.iface
        else:
            iface, channel = "virtual", args.iface
        bus = can.Bus(interface=iface, channel=channel)
        if getattr(args, "message_map", None):
            applied = m.set_message_map(args.message_map)
            print(f"message map override applied: {applied}", file=sys.stderr)
        learn = m.MessageNameLearner(args.learn)
        jsonl = open(args.jsonl, "a") if args.jsonl else None
        stats = BusStats()
        start = time.monotonic()
        count = 0
        try:
            while True:
                frame = await asyncio.to_thread(bus.recv, 0.25)
                if frame is None:
                    if args.duration and time.monotonic() - start >= args.duration:
                        break
                    continue
                count += 1
                event = decode_frame(frame)
                stats.observe(event)
                decoded = m.decode_msg(frame.arbitration_id, bytes(frame.data))
                learn.observe(decoded)
                if not args.quiet:
                    print(m.pretty_decode(m.decode_msg(frame.arbitration_id, bytes(frame.data))))
                if jsonl:
                    jsonl.write(json.dumps(event) + "\n")
                    jsonl.flush()
        except KeyboardInterrupt:
            pass
        finally:
            bus.shutdown()
            learn.flush()
            if jsonl:
                jsonl.close()
            print(f"\n{count} frames captured; learned map flushed", file=sys.stderr)
            if args.stats:
                print(stats.summary(), file=sys.stderr)
        return 0

    return asyncio.run(main())


def _node(args) -> int:
    import contextlib

    from .app import run

    if getattr(args, "message_map", None):
        from . import messages as m
        m.set_message_map(args.message_map)

    dd = int(args.dd, 0)
    run(role=args.role, iface=args.iface, channel=args.channel, dd=dd,
        state_dir=args.state_dir, fast=args.fast,
        spl=args.spl, dpl=args.dpl, prn=args.prn, subnet=args.subnet,
        link_local=args.link_local, et=args.et)
    return 0


def _emulate(args) -> int:
    from .emulator import EmulatorProfile, FurnaceEmulator

    if args.iface == "can0" and args.send and not args.confirm_isolated:
        raise SystemExit("transmission on can0 requires --confirm-isolated")
    if args.iface.startswith("can"):
        iface, channel = "socketcan", args.iface
    else:
        iface, channel = "virtual", args.channel or args.iface

    import can

    profile = EmulatorProfile.from_json(args.profile)
    bus = can.Bus(interface=iface, channel=channel)

    async def main() -> int:
        emulator = FurnaceEmulator(bus, profile, send_enabled=args.send)
        try:
            await emulator.run(args.duration)
        except KeyboardInterrupt:
            pass
        finally:
            bus.shutdown()
        print(f"{emulator.rx_count} RX, {emulator.tx_count} TX", file=sys.stderr)
        return 0

    return asyncio.run(main())


def _control(args) -> int:
    import can

    from . import messages as m
    from .control import FurnaceController, run_control_session

    if getattr(args, "message_map", None):
        m.set_message_map(args.message_map)

    if args.iface.startswith("can"):
        iface, channel = "socketcan", args.iface
    else:
        iface, channel = "virtual", args.channel or args.iface

    bus = can.Bus(interface=iface, channel=channel, ignore_own_messages=True)
    ctrl = FurnaceController(
        bus,
        sc_dd=int(args.sc_dd, 0),
        furnace_dd=int(args.furnace_dd, 0),
        keepalive_s=args.keepalive,
        watch=args.watch,
    )

    async def main() -> int:
        try:
            return await run_control_session(
                ctrl,
                blower=args.blower,
                heat=args.heat,
                cool=args.cool,
                humidifier=args.humidifier,
                cfm=args.cfm,
                diag=args.diag,
                hold=args.hold,
                keep_state=args.keep_state,
            )
        except KeyboardInterrupt:
            return 0
        finally:
            bus.shutdown()

    return asyncio.run(main())


def main() -> None:
    ap = argparse.ArgumentParser(prog="rsbus", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    mon = sub.add_parser("monitor", help="passive listener with full field decode")
    mon.add_argument("--iface", default="can0")
    mon.add_argument("--learn", help="write learned unknown-MID counts here")
    mon.add_argument("--message-map", help="JSON message-map override (real MID numbering from capture)")
    mon.add_argument("--jsonl", help="raw JSONL event log (one per frame)")
    mon.add_argument("--duration", type=float, default=0, help="stop after N seconds (0 = run until Ctrl-C)")
    mon.add_argument("--stats", action="store_true", help="per-ID period stats at exit")
    mon.add_argument("--quiet", action="store_true", help="no live decode lines")
    mon.set_defaults(func=_monitor)

    node = sub.add_parser("node", help="run a participating RSBus node (bench only)")
    node.add_argument("--role", choices=["device", "sc"], default="device")
    node.add_argument("--iface", default="can0", help="python-can interface (socketcan 'can0'/'can1' or 'virtual')")
    node.add_argument("--channel", default=None, help="channel for virtual interface (default: iface)")
    node.add_argument("--dd", default=None, help="device designator hex")
    node.add_argument("--state-dir", default=".rsbus-state")
    node.add_argument("--fast", action="store_true", help="compressed bench timings")
    node.add_argument("--spl", type=int, default=0)
    node.add_argument("--dpl", type=int, default=0)
    node.add_argument("--prn", type=int, default=0)
    node.add_argument("--subnet", type=int, default=0)
    node.add_argument("--message-map", default=None, help="JSON message-map override path (real MID numbering)")
    node.add_argument("--et", type=int, default=None, help="Equipment Type to announce (Table I; default 0x70 = UI class)")
    node.add_argument("--link-local", action="store_true", help="FIG. 13C-1e configuration-mode link-relay stand-in")
    node.set_defaults(func=_node)

    emu = sub.add_parser(
        "emulate",
        help="run a capture-driven furnace emulator (dry-run unless --send)",
    )
    emu.add_argument("--iface", default="can1", help="isolated thermostat-side interface")
    emu.add_argument("--channel", default=None, help="virtual channel name")
    emu.add_argument("--profile", required=True, help="JSON response/periodic profile")
    emu.add_argument("--duration", type=float, default=0, help="stop after N seconds")
    emu.add_argument("--send", action="store_true", help="enable transmission; dry-run is the default")
    emu.add_argument(
        "--confirm-isolated",
        action="store_true",
        help="confirm can0 is the isolated thermostat segment before transmitting",
    )
    emu.set_defaults(func=_emulate)

    ctl = sub.add_parser(
        "control",
        help="directly control an SL280UHV furnace (interactive REPL or one-shot flags)",
    )
    ctl.add_argument("--iface", default="can1", help="furnace-side CAN interface (default: can1)")
    ctl.add_argument("--channel", default=None, help="virtual channel name")
    ctl.add_argument("--sc-dd", default="0x00100001", help="Subnet Controller DD hex (default: 0x00100001)")
    ctl.add_argument("--furnace-dd", default="0x0033B7A6", help="Furnace DD hex (default: 0x0033B7A6)")
    ctl.add_argument("--keepalive", type=float, default=30.0, help="keepalive period in seconds (default: 30)")
    ctl.add_argument("--message-map", default=None, help="JSON message-map override path")
    ctl.add_argument("--watch", action="store_true", help="print live decoded RX frames")
    ctl.add_argument("--diag", action="store_true", help="enable Level 1 Diagnostics (live RPM/power/voltages)")
    ctl.add_argument("--blower", type=float, default=None, help="one-shot blower demand %% (0-100)")
    ctl.add_argument("--heat", type=float, default=None, help="one-shot heat demand %% (0-100)")
    ctl.add_argument("--cool", type=float, default=None, help="one-shot cool demand %% (0-100)")
    ctl.add_argument("--humidifier", type=float, default=None, help="one-shot humidifier demand %% (0-100)")
    ctl.add_argument("--cfm", type=int, default=None, help="write Continuous Fan CFM param 0x0013 (450-2350)")
    ctl.add_argument("--hold", type=float, default=0.0, help="seconds to hold one-shot command before shutting off")
    ctl.add_argument("--keep-state", action="store_true", help="do not turn demands off when exiting")
    ctl.set_defaults(func=_control)

    args = ap.parse_args()
    if args.cmd == "node" and args.channel is None:
        args.channel = args.iface if args.iface == "virtual" else args.iface
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
