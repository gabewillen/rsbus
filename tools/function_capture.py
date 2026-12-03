#!/usr/bin/env python3
"""Keyboard-driven RSBus function capture session.

The tool continuously records both CAN interfaces and lets the operator label
time ranges with one key.  Each labeled range gets its own JSONL file and
metadata record containing the thermostat state/value notes entered by the
operator.  The full session remains available for correlation across
functions.

By default this is capture-only and attaches to an already-running bridge.
Pass ``--bridge`` when this process should also forward can0 <-> can1.

Example:

    uv run python tools/function_capture.py
    uv run python tools/function_capture.py --bridge

Keys:
    i  idle/baseline       p  power-cycle/startup
    e  setup/discovery     d  diagnostics
    b  blower test         1  cooling stage 1
    2  cooling stage 2      3  heat stage 1
    4  heat stage 2         o  stop/off-delay
    a  alerts               c  custom function
    n  add a note/value     x  stop the active segment
    ?  show this menu       q  stop and quit

The session directory contains:

    session.json       session configuration and segment index
    frames.jsonl       every observed frame, with physical direction
    segments/*         labeled frame streams and metadata
    errors.jsonl       CAN/open/forwarding errors, if any
"""

from __future__ import annotations

import argparse
import json
import re
import select
import sys
import termios
import threading
import time
import tty
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

try:
    import can
except ImportError as exc:  # pragma: no cover - exercised on an uninstalled host
    raise SystemExit("python-can is required; run this with `uv run python ...`") from exc


SCENARIOS = OrderedDict(
    [
        ("i", "idle-baseline"),
        ("p", "power-cycle-startup"),
        ("e", "setup-discovery"),
        ("d", "diagnostics"),
        ("b", "blower-test"),
        ("1", "cooling-stage-1"),
        ("2", "cooling-stage-2"),
        ("3", "heat-stage-1"),
        ("4", "heat-stage-2"),
        ("o", "stop-off-delay"),
        ("a", "alerts"),
        ("c", "custom"),
    ]
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def slugify(value: str) -> str:
    value = re.sub(r"[^A-Za-z0-9._-]+", "-", value.strip().lower())
    return value.strip("-._") or "unnamed"


def parse_observations(text: str) -> dict[str, str]:
    """Extract simple ``name=value`` observations from a one-line note."""
    observations: dict[str, str] = {}
    for part in re.split(r"[;\n]+", text):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        value = value.strip()
        if name and value:
            observations[name] = value
    return observations


def json_line(path: Path, value: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(value, separators=(",", ":")) + "\n")
        stream.flush()


def frame_event(
    message: can.Message,
    rx_iface: str,
    tx_iface: str | None = None,
) -> dict[str, Any]:
    """Convert a python-can message to a direction-preserving event."""
    event: dict[str, Any] = {
        "type": "frame",
        "captured_at": utc_now(),
        "timestamp": float(message.timestamp or 0.0),
        "rx_iface": rx_iface,
        "direction": f"{rx_iface}->{tx_iface}" if tx_iface else rx_iface,
        "arbitration_id": int(message.arbitration_id),
        "arbitration_id_hex": f"0x{message.arbitration_id:X}",
        "is_extended_id": bool(message.is_extended_id),
        "is_remote_frame": bool(message.is_remote_frame),
        "is_error_frame": bool(message.is_error_frame),
        "dlc": len(message.data),
        "data": bytes(message.data).hex().upper(),
    }
    if tx_iface:
        event["tx_iface"] = tx_iface
    return event


class TerminalKeys:
    """Read single keys while restoring the terminal for line prompts."""

    def __init__(self) -> None:
        self._old: list[Any] | None = None

    def start(self) -> None:
        if not sys.stdin.isatty():
            raise RuntimeError("interactive capture requires a terminal")
        self._old = termios.tcgetattr(sys.stdin.fileno())
        tty.setcbreak(sys.stdin.fileno())

    def stop(self) -> None:
        if self._old is not None:
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self._old)
            self._old = None

    def read(self, timeout: float = 0.25) -> str | None:
        ready, _, _ = select.select([sys.stdin], [], [], timeout)
        if not ready:
            return None
        return sys.stdin.read(1)

    def prompt(self, message: str) -> str:
        self.stop()
        try:
            return input(message)
        finally:
            self.start()


class CaptureSession:
    """Persist a full capture plus independently labeled function segments."""

    def __init__(
        self,
        output_root: Path,
        source: str,
        dest: str,
        bridge: bool,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.path = output_root / f"thermostat-functions-{stamp}"
        self.path.mkdir(parents=True, exist_ok=False)
        (self.path / "segments").mkdir()
        self.frames_path = self.path / "frames.jsonl"
        self.errors_path = self.path / "errors.jsonl"
        self.source = source
        self.dest = dest
        self.bridge = bridge
        self._on_error = on_error
        self._lock = threading.Lock()
        self._active: dict[str, Any] | None = None
        self._active_stream: Any | None = None
        self._segments: list[dict[str, Any]] = []
        self._segment_number = 0
        self._frame_count = 0
        self._session_meta: dict[str, Any] = {
            "format": 1,
            "started_at": utc_now(),
            "source": source,
            "dest": dest,
            "bridge": bridge,
            "frames_file": "frames.jsonl",
            "frame_count": 0,
            "segments": self._segments,
        }
        self._write_session_meta()

    def _write_session_meta(self) -> None:
        temp = self.path / "session.json.tmp"
        temp.write_text(json.dumps(self._session_meta, indent=2) + "\n", encoding="utf-8")
        temp.replace(self.path / "session.json")

    def error(self, message: str) -> None:
        event = {"captured_at": utc_now(), "error": message}
        json_line(self.errors_path, event)
        if self._on_error:
            self._on_error(message)

    @property
    def active_label(self) -> str | None:
        return self._active["label"] if self._active else None

    def start_segment(self, label: str, key: str, description: str = "") -> Path:
        with self._lock:
            if self._active is not None:
                raise RuntimeError(f"segment already active: {self._active['label']}")
            self._segment_number += 1
            number = self._segment_number
            segment_name = f"{number:03d}-{slugify(label)}"
            segment_dir = self.path / "segments" / segment_name
            segment_dir.mkdir()
            self._active = {
                "number": number,
                "key": key,
                "label": label,
                "description": description,
                "started_at": utc_now(),
                "frame_count": 0,
                "notes": [],
                "observations": {},
                "directory": f"segments/{segment_name}",
            }
            self._active_stream = (segment_dir / "frames.jsonl").open("a", encoding="utf-8")
            self._write_active_meta()
            return segment_dir

    def _write_active_meta(self) -> None:
        if self._active is None:
            return
        segment_dir = self.path / self._active["directory"]
        (segment_dir / "segment.json").write_text(
            json.dumps(self._active, indent=2) + "\n", encoding="utf-8"
        )

    def add_note(self, note: str) -> None:
        note = note.strip()
        if not note:
            return
        with self._lock:
            if self._active is None:
                raise RuntimeError("no active segment")
            self._active["notes"].append({"at": utc_now(), "text": note})
            self._active.setdefault("observations", {}).update(parse_observations(note))
            self._write_active_meta()

    def record(self, event: dict[str, Any]) -> None:
        line = json.dumps(event, separators=(",", ":")) + "\n"
        with self._lock:
            with self.frames_path.open("a", encoding="utf-8") as stream:
                stream.write(line)
                stream.flush()
            self._frame_count += 1
            self._session_meta["frame_count"] = self._frame_count
            if self._active is not None and self._active_stream is not None:
                self._active_stream.write(line)
                self._active_stream.flush()
                self._active["frame_count"] += 1

    def stop_segment(self) -> dict[str, Any] | None:
        with self._lock:
            if self._active is None:
                return None
            self._active["ended_at"] = utc_now()
            self._write_active_meta()
            if self._active_stream is not None:
                self._active_stream.close()
                self._active_stream = None
            finished = dict(self._active)
            finished["notes"] = list(self._active["notes"])
            finished["observations"] = dict(self._active.get("observations", {}))
            self._segments.append(finished)
            self._active = None
            self._write_session_meta()
            return finished

    def close(self) -> None:
        if self._active is not None:
            self.stop_segment()
            self._session_meta["ended_at"] = utc_now()
        self._session_meta["frame_count"] = self._frame_count
        self._write_session_meta()


class CaptureWorker:
    """Receive frames, optionally forward them, and persist each event."""

    def __init__(self, session: CaptureSession) -> None:
        self.session = session
        self.stop_event = threading.Event()
        self.buses: dict[str, can.Bus] = {}
        self.threads: list[threading.Thread] = []

    def start(self) -> None:
        for iface in (self.session.source, self.session.dest):
            self.buses[iface] = can.Bus(
                interface="socketcan",
                channel=iface,
                ignore_own_messages=True,
            )
        if self.session.bridge:
            self._start_thread(self.session.source, self.session.dest, True)
            self._start_thread(self.session.dest, self.session.source, True)
        else:
            self._start_thread(self.session.source, None, False)
            self._start_thread(self.session.dest, None, False)

    def _start_thread(self, rx_iface: str, tx_iface: str | None, forward: bool) -> None:
        thread = threading.Thread(
            target=self._run,
            args=(rx_iface, tx_iface, forward),
            name=f"capture-{rx_iface}",
            daemon=True,
        )
        self.threads.append(thread)
        thread.start()

    def _run(self, rx_iface: str, tx_iface: str | None, forward: bool) -> None:
        rx_bus = self.buses[rx_iface]
        tx_bus = self.buses[tx_iface] if tx_iface else None
        while not self.stop_event.is_set():
            try:
                message = rx_bus.recv(timeout=0.25)
                if message is None:
                    continue
                event = frame_event(message, rx_iface, tx_iface if forward else None)
                if forward and tx_bus is not None:
                    tx_bus.send(
                        can.Message(
                            arbitration_id=message.arbitration_id,
                            data=bytes(message.data),
                            is_extended_id=message.is_extended_id,
                            is_remote_frame=message.is_remote_frame,
                            is_error_frame=message.is_error_frame,
                            bitrate_switch=message.bitrate_switch,
                            error_state_indicator=message.error_state_indicator,
                        )
                    )
                self.session.record(event)
            except can.CanError as exc:
                self.session.error(f"{rx_iface}: {exc}")
            except Exception as exc:  # keep the other direction alive
                self.session.error(f"{rx_iface}: unexpected error: {exc!r}")

    def close(self) -> None:
        self.stop_event.set()
        for thread in self.threads:
            thread.join(timeout=1.0)
        for bus in self.buses.values():
            bus.shutdown()
        self.buses.clear()


def menu_text(active: str | None) -> str:
    lines = ["\nRSBus function capture", "=====================", ""]
    for key, label in SCENARIOS.items():
        lines.append(f"  {key}  start {label}")
    lines.extend(
        [
            "  n  add a displayed value or note to the active segment",
            "  x  stop the active segment",
            "  ?  show this menu",
            "  q  stop and quit",
            "",
            f"Active: {active or 'none'}",
            "Press a function key when you begin that thermostat action.",
        ]
    )
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", default="can0", help="furnace-side interface (default: can0)")
    parser.add_argument("--dest", default="can1", help="thermostat-side interface (default: can1)")
    parser.add_argument("--output", type=Path, default=Path("captures"), help="session output directory")
    parser.add_argument("--bridge", action="store_true", help="forward frames in both directions while capturing")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    errors: list[str] = []

    def show_error(message: str) -> None:
        errors.append(message)
        print(f"\nCAN error: {message}", file=sys.stderr, flush=True)

    session = CaptureSession(args.output, args.source, args.dest, args.bridge, show_error)
    worker = CaptureWorker(session)
    keys = TerminalKeys()
    try:
        worker.start()
        keys.start()
    except Exception as exc:
        worker.close()
        session.close()
        print(f"Unable to start capture: {exc}", file=sys.stderr)
        return 2

    print(f"Session: {session.path}")
    print(f"Mode: {'bidirectional bridge + capture' if args.bridge else 'capture only'}")
    print(menu_text(None), flush=True)
    try:
        while True:
            key = keys.read()
            if key is None:
                continue
            if key == "q":
                break
            if key == "?":
                print(menu_text(session.active_label), flush=True)
                continue
            if key == "x":
                finished = session.stop_segment()
                print(
                    f"\nStopped {finished['label']} ({finished['frame_count']} frames)."
                    if finished
                    else "\nNo active segment.",
                    flush=True,
                )
                continue
            if key == "n":
                if session.active_label is None:
                    print("\nNo active segment.", flush=True)
                    continue
                note = keys.prompt("\nDisplayed values/note (blank cancels): ")
                if note.strip():
                    session.add_note(note)
                    print("Note saved.", flush=True)
                continue
            if key not in SCENARIOS:
                continue
            if session.active_label is not None:
                finished = session.stop_segment()
                print(
                    f"\nStopped {finished['label']} ({finished['frame_count']} frames).",
                    flush=True,
                )
            label = SCENARIOS[key]
            if label == "custom":
                label = keys.prompt("Custom function name: ").strip() or "custom"
            segment_dir = session.start_segment(label, key, f"Started with key {key}")
            print(f"\nStarted {label}; frames -> {segment_dir / 'frames.jsonl'}", flush=True)
    except KeyboardInterrupt:
        print("\nInterrupted.", flush=True)
    finally:
        keys.stop()
        worker.close()
        session.close()

    print(f"Capture saved to {session.path}")
    if errors:
        print(f"CAN errors recorded: {len(errors)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
