"""Tests for the direct Lennox RSBus furnace controller (`rsbus.control`)."""

from __future__ import annotations

import asyncio
import io
import sys
from pathlib import Path
from unittest.mock import patch

import can
import pytest

import rsbus
from rsbus import control as c


def test_frame_builders_and_validation():
    arb, data = c.build_demand_frame("blower", 100.0)
    assert arb == 0x0C220800 and data == bytes.fromhex("04C8000000")

    arb, data = c.build_demand_frame("heat", 70.0, system_mode=0x02)
    assert arb == 0x0C221800 and data == bytes.fromhex("028C000000")

    arb, data = c.build_demand_frame("cool", 67.0)
    assert arb == 0x0C224800 and data == bytes.fromhex("0486000000")

    arb, data = c.build_demand_frame("humidifier", 0.0)
    assert arb == 0x0C225800 and data == bytes.fromhex("0400000000")

    with pytest.raises(ValueError, match="unknown service"):
        c.build_demand_frame("bogus", 50.0)
    with pytest.raises(ValueError, match="percentage"):
        c.build_demand_frame("blower", 101.0)
    with pytest.raises(ValueError, match="percentage"):
        c.build_demand_frame("blower", -1.0)

    assert c.build_diag_mode_frame(0x0033B7A6, True) == (0x06081000, bytes.fromhex("0033B7A680"))
    assert c.build_diag_mode_frame(0x0033B7A6, False) == (0x06081000, bytes.fromhex("0033B7A600"))

    assert c.build_param_write_frame(0x0013, (1125).to_bytes(2, "big")) == (
        0x070A1000,
        bytes.fromhex("06001000130465"),
    )
    with pytest.raises(ValueError, match="single-frame"):
        c.build_param_write_frame(0x0013, b"\x00\x01\x02\x03")

    assert c.build_heartbeat_frame(0x00100001) == (0x0C080000, bytes.fromhex("00100001"))
    clk_id, clk_data = c.build_clock_frame(c.LENNOX_EPOCH_OFFSET + 60)
    assert clk_id == 0x0C008000 and clk_data == bytes.fromhex("0000003C80")
    assert c.build_clock_frame()[0] == 0x0C008000

    assert c.build_sc_status_frame({"blower": 0.0}) == (0x0C200000, bytes.fromhex("607F0000"))
    assert c.build_sc_status_frame({"heat": 70.0, "humidifier": 100.0}) == (
        0x0C200000,
        bytes.fromhex("607F8201"),
    )
    assert c.build_assignment_frame(0x0033B7A6) == (0x14620100, bytes.fromhex("0033B7A61810"))
    assert c.build_change_state_frame(0x00100001) == (0x0C1AA800, bytes.fromhex("001000018401"))


def _drain(bus: can.BusABC) -> list[can.Message]:
    out = []
    while True:
        msg = bus.recv(0.01)
        if msg is None:
            return out
        out.append(msg)


def test_controller_rx_state_and_auto_assignment():
    tx_bus = can.Bus(interface="virtual", channel="ctl-rx-test")
    peer = can.Bus(interface="virtual", channel="ctl-rx-test")
    buf = io.StringIO()
    try:
        ctrl = c.FurnaceController(tx_bus, watch=True, out=buf, clock=lambda: c.LENNOX_EPOCH_OFFSET + 120)
        assert "all off" in ctrl.state.summary()

        # Startup broadcast triggers auto-assignment + operational change state
        ctrl.handle_rx(can.Message(arbitration_id=0x0C706040, data=bytes.fromhex("0033B7A6590601BE"), is_extended_id=True))
        sent = _drain(peer)
        assert [m.arbitration_id for m in sent] == [0x14620100, 0x0C1AA800]
        assert ctrl.state.furnace_dd == 0x0033B7A6

        # Short startup frame doesn't auto-assign
        ctrl.handle_rx(can.Message(arbitration_id=0x0C706040, data=b"\x01\x02", is_extended_id=True))
        assert _drain(peer) == []

        # Telemetry frames update state
        ctrl.handle_rx(can.Message(arbitration_id=0x0C200840, data=bytes.fromhex("E07F8C04658800"), is_extended_id=True))
        ctrl.handle_rx(can.Message(arbitration_id=0x0D030840, data=bytes.fromhex("034E37081379"), is_extended_id=True))
        ctrl.handle_rx(can.Message(arbitration_id=0x0D050840, data=bytes.fromhex("072801B30710"), is_extended_id=True))
        ctrl.handle_rx(can.Message(arbitration_id=0x0D010840, data=bytes.fromhex("36A02000000010"), is_extended_id=True))
        ctrl.handle_rx(can.Message(arbitration_id=0x0F0E5840, data=bytes.fromhex("50E700C004"), is_extended_id=True))
        ctrl.handle_rx(can.Message(arbitration_id=0x06021000, data=bytes.fromhex("050013010465"), is_extended_id=True))
        # Unrelated observed frame (thermostat status) and unobserved frame
        ctrl.handle_rx(can.Message(arbitration_id=0x0C200900, data=bytes.fromhex("E07F00004714733E"), is_extended_id=True))
        ctrl.handle_rx(can.Message(arbitration_id=0x0C410800, data=bytes.fromhex("008000"), is_extended_id=True))

        summary = ctrl.state.summary()
        assert "CFM=1125" in summary
        assert "RPM=846" in summary
        assert "Line=114.5V" in summary
        assert "trial_for_ignition" in summary
        assert "[229]" in summary
        assert "050013010465" in summary
        assert "[RX]" in buf.getvalue()

        # Clear alert + turn off watch
        ctrl.watch = False
        ctrl.handle_rx(can.Message(arbitration_id=0x0F4E5840, data=bytes.fromhex("5AFF07C004"), is_extended_id=True))
        assert ctrl.state.active_alerts == set()
        assert "Alerts:" not in ctrl.state.summary()
    finally:
        tx_bus.shutdown()
        peer.shutdown()


def test_execute_commands():
    bus = can.Bus(interface="virtual", channel="ctl-cmd-test")
    peer = can.Bus(interface="virtual", channel="ctl-cmd-test")
    try:
        ctrl = c.FurnaceController(bus)
        assert c.execute_command(ctrl, "   ") == (True, "")
        assert c.execute_command(ctrl, "help")[0] is True
        assert "Furnace DD:" in c.execute_command(ctrl, "status")[1]
        assert "Usage:" in c.execute_command(ctrl, "fan")[1]
        assert "Error:" in c.execute_command(ctrl, "fan 150")[1]
        assert "Set blower demand to 75.0%." == c.execute_command(ctrl, "fan 75")[1]
        assert "All demands set to 0%." == c.execute_command(ctrl, "off")[1]
        assert "Usage:" in c.execute_command(ctrl, "cfm")[1]
        assert "Error:" in c.execute_command(ctrl, "cfm 100")[1]
        assert "1200 CFM" in c.execute_command(ctrl, "cfm 1200")[1]
        assert "Usage:" in c.execute_command(ctrl, "diag")[1]
        assert "enabled" in c.execute_command(ctrl, "diag on")[1]
        assert "disabled" in c.execute_command(ctrl, "diag off")[1]
        assert "Usage:" in c.execute_command(ctrl, "watch")[1]
        assert "enabled" in c.execute_command(ctrl, "watch on")[1]
        assert "Usage:" in c.execute_command(ctrl, "param 0x13")[1]
        assert "Error:" in c.execute_command(ctrl, "param 0x13 ZZZZ")[1]
        assert "0x0013" in c.execute_command(ctrl, "param 0x0013 0465")[1]
        assert "Usage:" in c.execute_command(ctrl, "raw 0x1")[1]
        assert "Error:" in c.execute_command(ctrl, "raw 0x1 ZZZZ")[1]
        assert "0x0C220800#0400000000" in c.execute_command(ctrl, "raw 0x0C220800 0400000000")[1]
        assert "Unknown command" in c.execute_command(ctrl, "nope")[1]
        assert c.execute_command(ctrl, "quit")[0] is False
    finally:
        bus.shutdown()
        peer.shutdown()


@pytest.mark.asyncio
async def test_run_control_session_one_shot_and_repl():
    bus = can.Bus(interface="virtual", channel="ctl-async-1")
    peer = can.Bus(interface="virtual", channel="ctl-async-1")
    out = io.StringIO()
    try:
        ctrl = c.FurnaceController(bus, keepalive_s=0.05, out=out)
        # Send a frame from peer so _rx_loop receives a real message
        peer.send(can.Message(arbitration_id=0x0C200840, data=bytes.fromhex("E07F0004658000"), is_extended_id=True))
        rc = await c.run_control_session(
            ctrl,
            blower=100.0,
            cfm=1125,
            diag=True,
            hold=0.12,
            out=out,
        )
        assert rc == 0
        assert ctrl.state.demands["blower"] == 0.0
        assert ctrl.state.diag_enabled is False
        assert "CFM=1125" in out.getvalue()
    finally:
        bus.shutdown()
        peer.shutdown()

    # Interactive REPL with quit + keep_state=True, and EOF exit
    bus2 = can.Bus(interface="virtual", channel="ctl-async-2")
    out2 = io.StringIO()
    cmds = iter(["", "blower 50", "quit"])
    try:
        ctrl2 = c.FurnaceController(bus2, keepalive_s=10.0, out=out2)
        rc = await c.run_control_session(ctrl2, keep_state=True, input_fn=lambda _: next(cmds), out=out2)
        assert rc == 0
        assert ctrl2.state.demands["blower"] == 50.0
    finally:
        bus2.shutdown()

    bus3 = can.Bus(interface="virtual", channel="ctl-async-3")
    try:
        ctrl3 = c.FurnaceController(bus3, keepalive_s=10.0, out=io.StringIO())
        def raise_eof(_prompt: str) -> str:
            raise EOFError
        rc = await c.run_control_session(ctrl3, input_fn=raise_eof, out=io.StringIO())
        assert rc == 0
    finally:
        bus3.shutdown()


def test_cli_control_virtual_and_socketcan():
    from rsbus import messages as m

    saved = (
        dict(m.SC_MID_ASSIGNMENTS),
        dict(m.BROADCAST_MID_ASSIGNMENTS),
        dict(m.UIG_MID_ASSIGNMENTS),
        dict(m.DIAG_MID_ASSIGNMENTS),
    )
    map_path = str(Path(__file__).resolve().parents[1] / "examples" / "lennox-sl280uhv-map.json")
    try:
        with patch.object(
            sys,
            "argv",
            ["rsbus", "control", "--iface", "virtual", "--channel", "ctl-cli", "--message-map", map_path, "--blower", "50", "--hold", "0.02"],
        ):
            with pytest.raises(SystemExit) as exc:
                rsbus.main()
            assert exc.value.code == 0
    finally:
        m.SC_MID_ASSIGNMENTS.clear(); m.SC_MID_ASSIGNMENTS.update(saved[0])
        m.BROADCAST_MID_ASSIGNMENTS.clear(); m.BROADCAST_MID_ASSIGNMENTS.update(saved[1])
        m.UIG_MID_ASSIGNMENTS.clear(); m.UIG_MID_ASSIGNMENTS.update(saved[2])
        m.DIAG_MID_ASSIGNMENTS.clear(); m.DIAG_MID_ASSIGNMENTS.update(saved[3])
        m._rebuild_name_maps()

    # Exercise socketcan branch + KeyboardInterrupt handling via mocked can.Bus
    class FakeBus:
        def send(self, msg): pass
        def recv(self, timeout=0.1): return None
        def shutdown(self): self.closed = True

    fake = FakeBus()
    with patch("can.Bus", return_value=fake) as mock_bus, \
         patch("rsbus.control.run_control_session", side_effect=KeyboardInterrupt), \
         patch.object(sys, "argv", ["rsbus", "control", "--iface", "can1"]):
        with pytest.raises(SystemExit) as exc:
            rsbus.main()
        assert exc.value.code == 0
        assert fake.closed is True
        assert mock_bus.call_args.kwargs["interface"] == "socketcan"
