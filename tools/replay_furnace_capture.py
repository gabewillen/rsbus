#!/usr/bin/env python3
"""Replay the CAN0-originated side of a successful bridged capture.

The direction log identifies which frames arrived from the furnace segment;
the CAN0 candump supplies their original timestamps. Frames are sent on the
target interface in the same order and at the same relative intervals.
"""
from __future__ import annotations

import argparse
import re
import time
import can

RAW = re.compile(r"\(([^)]+)\) can0 ([0-9A-Fa-f]+)#([0-9A-Fa-f]*)")
DIR = re.compile(r"can0 RX (0x[0-9A-Fa-f]+) ([0-9A-Fa-f]*) -> can1")


def read_raw(path: str):
    for line in open(path):
        match = RAW.search(line)
        if match:
            yield float(match.group(1)), int(match.group(2), 16), bytes.fromhex(match.group(3))


def read_direction(path: str):
    for line in open(path):
        match = DIR.search(line)
        if match:
            yield int(match.group(1), 0), bytes.fromhex(match.group(2))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--raw", required=True)
    parser.add_argument("--directions", required=True)
    parser.add_argument("--iface", default="can1")
    parser.add_argument("--duration", type=float, default=0.0)
    args = parser.parse_args()

    raw = list(read_raw(args.raw))
    selected = []
    cursor = 0
    for arbitration_id, data in read_direction(args.directions):
        while cursor < len(raw):
            timestamp, raw_id, raw_data = raw[cursor]
            cursor += 1
            if raw_id == arbitration_id and raw_data == data:
                selected.append((timestamp, arbitration_id, data))
                break

    if not selected:
        raise SystemExit("no furnace-side frames matched")

    bus = can.Bus(interface="socketcan", channel=args.iface,
                  ignore_own_messages=True)
    started = time.monotonic()
    base = selected[0][0]
    sent = 0
    try:
        while not args.duration or time.monotonic() - started < args.duration:
            cycle_start = time.monotonic()
            for timestamp, arbitration_id, data in selected:
                if args.duration and time.monotonic() - started >= args.duration:
                    break
                delay = timestamp - base
                target = cycle_start + delay
                remaining = target - time.monotonic()
                if remaining > 0:
                    time.sleep(remaining)
                bus.send(can.Message(arbitration_id=arbitration_id, data=data,
                                     is_extended_id=True))
                sent += 1
                print(f"TX 0x{arbitration_id:08X} {data.hex().upper()}", flush=True)
            if not args.duration:
                break
    finally:
        bus.shutdown()
    print(f"frames={sent} selected={len(selected)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
