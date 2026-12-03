#!/usr/bin/env python3
"""SocketCAN bridge for the two-channel CAN HAT.

Frames received on ``--source`` are forwarded to ``--dest``. With
``--bidirectional``, both interfaces are forwarded in parallel. Own-message
echoes are ignored to prevent a forwarding loop.
"""

from __future__ import annotations

import argparse
import threading
import time

import can


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", default="can0")
    parser.add_argument("--dest", default="can1")
    parser.add_argument("--duration", type=float, default=0.0,
                        help="seconds to run; 0 runs until interrupted")
    parser.add_argument("--bidirectional", action="store_true",
                        help="forward frames in both directions")
    args = parser.parse_args(argv)

    source = can.Bus(interface="socketcan", channel=args.source,
                     ignore_own_messages=True)
    dest = can.Bus(interface="socketcan", channel=args.dest,
                   ignore_own_messages=True)
    counts = {"received": 0, "forwarded": 0, "errors": 0}
    lock = threading.Lock()
    started = time.monotonic()

    def forward(rx: can.Bus, tx: can.Bus, rx_name: str, tx_name: str) -> None:
        while not args.duration or time.monotonic() - started < args.duration:
            try:
                message = rx.recv(timeout=0.25)
                if message is None:
                    continue
                with lock:
                    counts["received"] += 1
                forwarded_message = can.Message(
                    arbitration_id=message.arbitration_id,
                    data=bytes(message.data),
                    is_extended_id=message.is_extended_id,
                    is_remote_frame=message.is_remote_frame,
                    is_error_frame=message.is_error_frame,
                    bitrate_switch=message.bitrate_switch,
                    error_state_indicator=message.error_state_indicator,
                )
                tx.send(forwarded_message)
                with lock:
                    counts["forwarded"] += 1
                print(
                    f"{message.timestamp:.6f} {rx_name} RX {message.arbitration_id:#x} "
                    f"{bytes(message.data).hex().upper()} -> {tx_name}",
                    flush=True,
                )
            except can.CanError as exc:
                with lock:
                    counts["errors"] += 1
                print(f"{rx_name} CAN error: {exc}", flush=True)

    threads = [threading.Thread(target=forward,
                                 args=(source, dest, args.source, args.dest))]
    if args.bidirectional:
        threads.append(threading.Thread(target=forward,
                                         args=(dest, source, args.dest, args.source)))
    for thread in threads:
        thread.start()
    try:
        for thread in threads:
            thread.join()
    except KeyboardInterrupt:
        pass
    finally:
        source.shutdown()
        dest.shutdown()
    print(f"received={counts['received']} forwarded={counts['forwarded']} "
          f"errors={counts['errors']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
