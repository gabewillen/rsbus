"""Safe, virtual-CAN tests for the isolated furnace emulator."""

import can

from rsbus.emulator import (
    EmulatorProfile,
    FramePattern,
    FurnaceEmulator,
    OutboundFrame,
    ResponseRule,
)


def _bus_pair(channel):
    emulator_bus = can.Bus(interface="virtual", channel=channel)
    peer = can.Bus(interface="virtual", channel=channel)
    return emulator_bus, peer


def test_profile_loads_exact_masked_and_periodic_rules(tmp_path):
    path = tmp_path / "profile.json"
    path.write_text("""
    {
      "responses": [{
        "match": {
          "arbitration_id": "0x123",
          "data": "aa 00",
          "data_mask": "ff 00"
        },
        "send": [
          {"arbitration_id": "0x456", "data": "0102"},
          {"arbitration_id": "0x457", "data": [3, 4], "delay_s": 0.01}
        ]
      }],
      "periodic": [{
        "arbitration_id": "0x458", "data": "05", "period_s": 1
      }]
    }
    """)
    profile = EmulatorProfile.from_json(path)
    assert len(profile.responses) == 1
    assert profile.responses[0].match.matches(
        can.Message(arbitration_id=0x123, data=b"\xaa\x7f", is_extended_id=True)
    )
    assert len(profile.responses[0].sends) == 2
    assert profile.periodic[0].period_s == 1


async def test_dry_run_never_transmits():
    bus, peer = _bus_pair("emu-dry-run")
    profile = EmulatorProfile.from_json("examples/furnace-emulator-skeleton.json")
    emulator = FurnaceEmulator(bus, profile)
    await emulator.process(can.Message(arbitration_id=0x123, data=b"\x00",
                                       is_extended_id=True))
    assert peer.recv(0.05) is None
    assert emulator.rx_count == 1
    assert emulator.tx_count == 0
    bus.shutdown()
    peer.shutdown()


async def test_response_transmits_only_when_enabled():
    bus, peer = _bus_pair("emu-response")
    profile = EmulatorProfile(
        responses=(
            ResponseRule(
                match=FramePattern(0x123, b"\xaa"),
                sends=(OutboundFrame(0x456, b"\x01\x02"),),
            ),
        ),
    )
    emulator = FurnaceEmulator(bus, profile, send_enabled=True)
    await emulator.process(can.Message(arbitration_id=0x123, data=b"\xaa",
                                       is_extended_id=True))
    result = peer.recv(0.5)
    assert result is not None
    assert result.arbitration_id == 0x456
    assert bytes(result.data) == b"\x01\x02"
    assert emulator.tx_count == 1
    bus.shutdown()
    peer.shutdown()
