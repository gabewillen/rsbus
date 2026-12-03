#!/usr/bin/env python3
"""Answer CAN1 requests using the following CAN0 frames from a bridge trace."""
from __future__ import annotations

import argparse
import re
import time
import can

EVENT = re.compile(r"(can[01]) RX (0x[0-9A-Fa-f]+) ([0-9A-Fa-f]*) -> can[01]")


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--raw", required=True)
    p.add_argument("--directions", required=True)
    p.add_argument("--iface", default="can1")
    p.add_argument("--duration", type=float, default=0)
    p.add_argument("--max-replies", type=int, default=8,
                   help="maximum immediate CAN0 frames sent per CAN1 request")
    a = p.parse_args()

    events = []
    for line in open(a.directions):
        m = EVENT.search(line)
        if not m:
            continue
        side, ident, data = m.group(1), int(m.group(2), 0), bytes.fromhex(m.group(3))
        events.append((side, ident, data))

    replies: dict[tuple[int, bytes], list[tuple[float, int, bytes]]] = {}
    for i, (side, ident, data) in enumerate(events):
        if side != "can1":
            continue
        out = []
        for next_side, next_id, next_data in events[i + 1:]:
            if next_side == "can1":
                break
            out.append((0.02, next_id, next_data))
        replies.setdefault((ident, data), out[:a.max_replies])

    bus = can.Bus(interface="socketcan", channel=a.iface, ignore_own_messages=True)
    start = time.monotonic()
    try:
        while not a.duration or time.monotonic() - start < a.duration:
            message = bus.recv(0.25)
            if message is None:
                continue
            key = (message.arbitration_id, bytes(message.data))
            sequence = replies.get(key)
            print(f"RX 0x{message.arbitration_id:08X} {bytes(message.data).hex().upper()} "
                  f"matches={len(sequence) if sequence is not None else 0}", flush=True)
            if sequence is None:
                continue
            for delay, ident, data in sequence:
                if delay:
                    time.sleep(min(delay, 2.0))
                bus.send(can.Message(arbitration_id=ident, data=data, is_extended_id=True))
                print(f"TX 0x{ident:08X} {data.hex().upper()}", flush=True)
    finally:
        bus.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
