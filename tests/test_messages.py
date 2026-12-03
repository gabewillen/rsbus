"""Full codec coverage — every class, payload spec, learner, pretty_decode."""

import json

import pytest

from rsbus import messages as m


def test_class3_alarm_roundtrip():
    arb, data = m.encode_msg("CONFIGURATION_ALARM",
                             {"alarm_no": 5, "set_clear": 0, "src_dd": 0x0102},
                             al=1)
    d = m.decode_msg(arb, data)
    assert d["msg"] == "CONFIGURATION_ALARM"
    assert d["al"] == 1
    assert d["fields"]["alarm_no"] == 5


def test_class1_uig_roundtrip():
    arb = m.build_class1_id(0x42, uiid=3, et=0x70, ds=0, ss=0)
    d = m.decode_id(arb)
    assert d["class"] == 1
    assert d["c1mid"] == 0x42
    assert d["uiid"] == 3


def test_class6_diag_roundtrip():
    arb, data = m.encode_msg("DIAG_RESPONSE", {"et": 0x20, "dd10": 0x123},
                             uiid=2, ss=0)
    d = m.decode_msg(arb, data)
    assert d["msg"] == "DIAG_RESPONSE"
    assert d["fields"]["et"] == 0x20


def test_decode_id_all_classes():
    for cls, builder in [(1, m.build_class1_id), (3, m.build_class3_id),
                         (5, m.build_class5_id), (6, m.build_class6_id)]:
        arb = builder(0x01)
        d = m.decode_id(arb)
        assert d["class"] == cls


def test_pretty_decode():
    arb, data = m.encode_msg("DEVICE_STARTUP",
                             {"dd": 0x11223344, "et": 0x30, "cf": 0x8F},
                             ds=0, ss=0)
    d = m.decode_msg(arb, data)
    text = m.pretty_decode(d)
    assert "DEVICE_STARTUP" in text
    assert "id=" in text


def test_pretty_decode_unknown():
    arb = m.build_class5_id(0x3FE, ds=0, ss=0)
    d = m.decode_msg(arb, b"")
    text = m.pretty_decode(d)
    assert "?" in text


def test_decode_cf_flags():
    flags = m.decode_cf_flags(0x8F)
    assert flags["configured"] is True       # CF0 set
    assert flags["soft_disabled"] is True    # CF4 clear → soft disabled
    assert flags["replacement_part"] is False  # CF5 clear
    flags_enabled = m.decode_cf_flags(0x1F)
    assert flags_enabled["soft_disabled"] is False  # CF4 set (0x10)
    flags2 = m.decode_cf_flags(0x00)
    assert flags2["configured"] is False
    assert flags2["soft_disabled"] is True


def test_message_learner_observes_and_persists(tmp_path):
    p = tmp_path / "learn.json"
    learner = m.MessageNameLearner(p)
    arb = m.build_class5_id(0x3FE, ds=0, ss=0)
    d = m.decode_msg(arb, b"")
    learner.observe(d)
    import pathlib as pl
    data = json.loads(p.read_text())
    assert "class5" in data


def test_message_learner_skips_known(tmp_path):
    p = tmp_path / "learn-known.json"
    learner = m.MessageNameLearner(p)
    arb = m.build_class5_id(0x102, ds=0, ss=0)
    d = m.decode_msg(arb, b"")
    learner.observe(d)   # known → no observation
    assert not p.exists()


def test_all_specs_have_payloads():
    """Every registered message name has a spec entry."""
    for name in m.SC_MID_ASSIGNMENTS:
        assert name in m.MESSAGE_SPECS, f"missing spec for {name}"
    for name in m.BROADCAST_MID_ASSIGNMENTS:
        assert name in m.MESSAGE_SPECS, f"missing spec for {name}"
    for name in m.UIG_MID_ASSIGNMENTS:
        assert name in m.MESSAGE_SPECS, f"missing spec for {name}"
    for name in m.DIAG_MID_ASSIGNMENTS:
        assert name in m.MESSAGE_SPECS, f"missing spec for {name}"


def test_encode_missing_message():
    with pytest.raises(KeyError):
        m.encode_msg("NONEXISTENT", {})


def test_decode_zero_arb():
    d = m.decode_id(0)
    assert d["class"] == 0
    assert d.get("msg") is None


def test_decode_observed_live_frames():
    """Verify every production decoder branch against captured SL280UHV + 49W95 frames."""
    # Non-class-3 returns None
    assert m.decode_observed_frame(0x14620100, bytes.fromhex("0033B7A61810")) is None
    # Unknown Class 3 MID returns None
    assert m.decode_observed_frame(0x0C410800, bytes.fromhex("008000")) is None
    # Wrong ET/length on C3MID 0x0200 returns None
    assert m.decode_observed_frame(0x0C200000, bytes.fromhex("607F0000")) is None
    assert m.decode_observed_frame(0x0C200840, b"\x00\x01") is None
    assert m.decode_observed_frame(0x0C200900, b"\x00\x01") is None

    # Furnace status (0x0C200840): Stage 2 cooling = 1600 CFM, Heating = 100%
    d = m.decode_msg(0x0C200840, bytes.fromhex("907FC8064080A0"))
    obs = d["observed"]
    assert obs["kind"] == "furnace_status"
    assert obs["blower_cfm"] == 1600
    assert obs["heating_rate_pct"] == 100.0
    assert obs["auto_start_delay"] is False
    assert obs["blower_off_delay"] is False
    assert "cfm=1600" in m.pretty_decode(d)

    # Thermostat status (0x0C200900): 71.0625 F, 62% RH
    d = m.decode_msg(0x0C200900, bytes.fromhex("E07F00004714733E"))
    obs = d["observed"]
    assert obs["kind"] == "thermostat_status"
    assert obs["indoor_temp_f"] == pytest.approx(71.0625)
    assert obs["indoor_humidity_pct"] == 62
    assert "indoor=71.1F" in m.pretty_decode(d)

    # Demand commands (0x0C220/1/4/5)
    for arb, svc, raw, pct, mode in [
        (0x0C220800, "blower", "04C8000000", 100.0, 0x04),
        (0x0C221800, "heat", "028C000000", 70.0, 0x02),
        (0x0C224800, "cool", "0286000000", 67.0, 0x02),
        (0x0C225800, "humidifier", "02C8000000", 100.0, 0x02),
    ]:
        d = m.decode_msg(arb, bytes.fromhex(raw))
        assert d["observed"] == {
            "kind": "demand",
            "service": svc,
            "system_mode": mode,
            "demand_pct": pct,
        }
        assert f"demand={svc}:{pct:.1f}%" in m.pretty_decode(d)
    assert m.decode_observed_frame(0x0C220800, b"\x02") is None

    # Furnace ignition & switches (0x0D010840): Prepurge + pressure switches closed + retry 1
    d = m.decode_msg(0x0D010840, bytes.fromhex("36A00400000010"))
    obs = d["observed"]
    assert obs["kind"] == "furnace_ignition_diag"
    assert obs["high_pressure_switch"] is True
    assert obs["low_pressure_switch"] is True
    assert obs["primary_limit_switch"] is True
    assert obs["rollout_switch"] is True
    assert obs["interpurge"] is True
    assert obs["prepurge"] is False
    assert obs["flame_current_ua"] == 0.0
    assert obs["recycle_count"] == 1
    assert m.decode_observed_frame(0x0D010840, b"\x00") is None
    assert "id=" in m.pretty_decode(d)

    # Furnace blower diag (0x0D030840): 1147 RPM, 67.5% power
    d = m.decode_msg(0x0D030840, bytes.fromhex("047B87081299"))
    assert d["observed"]["blower_rpm"] == 1147
    assert d["observed"]["blower_power_pct"] == 67.5
    assert "rpm=1147" in m.pretty_decode(d)
    assert m.decode_observed_frame(0x0D030840, b"\x00") is None

    # Furnace electrical voltages (0x0D050840): 6-byte and 8-byte variants
    d6 = m.decode_msg(0x0D050840, bytes.fromhex("070801890710"))
    assert d6["observed"]["line_voltage_v"] == pytest.approx(112.5)
    assert d6["observed"]["vac_24_v"] == pytest.approx(24.5625)
    assert d6["observed"]["igniter_voltage_v"] == pytest.approx(113.0)
    assert "neutral_voltage_v" not in d6["observed"]
    assert "ign=113.0V" in m.pretty_decode(d6)
    d8 = m.decode_msg(0x0D050840, bytes.fromhex("072801B300000000"))
    assert d8["observed"]["neutral_voltage_v"] == 0.0
    assert m.decode_observed_frame(0x0D050840, b"\x00") is None

    # Temperature sensors (0x0C300040 / 0x0C305840): open, positive, and negative Q12.4
    assert m.decode_observed_frame(0x0C300040, bytes.fromhex("8000"))["outdoor_temp_f"] is None
    assert m.decode_observed_frame(0x0C305840, bytes.fromhex("0460"))["discharge_air_temp_f"] == pytest.approx(70.0)
    assert m.decode_observed_frame(0x0C300040, bytes.fromhex("FF00"))["outdoor_temp_f"] == pytest.approx(-16.0)
    assert m.decode_observed_frame(0x0C300040, b"\x00") is None

    # System clock (0x0C008000)
    d_clk = m.decode_msg(0x0C008000, bytes.fromhex("30BE0F3A80"))
    assert d_clk["observed"]["lennox_epoch_s"] == 0x30BE0F3A
    assert m.decode_observed_frame(0x0C008000, b"\x00") is None

    # Class 3 alarms (AL=1): Alert 229 set vs cleared
    d_set = m.decode_msg(0x0F0E5840, bytes.fromhex("50E700C004"))
    assert d_set["al"] == 1
    assert d_set["observed"]["alert_code"] == 229
    assert d_set["observed"]["cleared"] is False
    assert "alert=229(set)" in m.pretty_decode(d_set)
    d_clr = m.decode_msg(0x0F4E5840, bytes.fromhex("5AFF07C004"))
    assert d_clr["observed"]["alert_code"] == 229
    assert d_clr["observed"]["cleared"] is True
    assert "alert=229(clear)" in m.pretty_decode(d_clr)

    # Class 1 Zone Mode / Setpoints / Fan / Humidity
    d_zs = m.decode_msg(0x06140000, bytes.fromhex("004B05502C0480C8"))
    assert d_zs["observed"] == {
        "kind": "zone_state",
        "heat_setpoint_f": 75.0,
        "cool_setpoint_f": 85.0,
        "system_mode": "heat",
        "fan_mode": "auto",
        "active_state": 4,
        "display_temp_f": 72.0,
        "zone_demand_pct": 100.0,
    }
    assert "heat/auto heat=75.0F cool=85.0F" in m.pretty_decode(d_zs)
    d_zc = m.decode_msg(0x065C0000, bytes.fromhex("0041050068"))
    assert d_zc["observed"]["kind"] == "zone_setpoint_cmd"
    assert d_zc["observed"]["system_mode"] == "heat_cool"
    assert d_zc["observed"]["heat_setpoint_f"] == 65.0
    assert d_zc["observed"]["cool_setpoint_f"] == 80.0
    assert "heat_cool/auto" in m.pretty_decode(d_zc)
    d_circ = m.decode_msg(0x065C0000, bytes.fromhex("004B055010"))
    assert d_circ["observed"]["system_mode"] == "off"
    assert d_circ["observed"]["fan_mode"] == "circulate"
    d_hs = m.decode_msg(0x06440000, bytes.fromhex("0356645A50544A64"))
    assert d_hs["observed"]["kind"] == "humidity_state"
    assert d_hs["observed"]["humidify_setpoint_pct"] == 43.0
    assert d_hs["observed"]["dehumidify_setpoint_pct"] == 50.0
    assert "hum=43.0% dehum=50.0%" in m.pretty_decode(d_hs)
    d_hc = m.decode_msg(0x066C0000, bytes.fromhex("015664"))
    assert d_hc["observed"]["kind"] == "humidity_set_cmd"
    assert "hum=43.0%" in m.pretty_decode(d_hc)
    # Non-matching Class 1 frames return None
    assert m.decode_observed_frame(0x06460000, bytes.fromhex("101702402030BE0F")) is None
    assert m.decode_observed_frame(0x06140000, b"\x00") is None
    assert m.decode_observed_frame(0x065C0000, b"\x00") is None
    assert m.decode_observed_frame(0x06440000, b"\x00") is None
    assert m.decode_observed_frame(0x066C0000, b"\x00") is None


def test_real_lennox_message_map_loads():
    """The real Lennox SL280UHV map loads cleanly and names live frames."""
    from pathlib import Path
    saved = (
        dict(m.SC_MID_ASSIGNMENTS),
        dict(m.BROADCAST_MID_ASSIGNMENTS),
        dict(m.UIG_MID_ASSIGNMENTS),
        dict(m.DIAG_MID_ASSIGNMENTS),
    )
    try:
        map_path = Path(__file__).resolve().parents[1] / "examples" / "lennox-sl280uhv-map.json"
        merged = m.set_message_map(map_path)
        assert "class3" in merged
        assert m.decode_id(0x0C221800)["msg"] == "DEMAND_HEAT"
        assert m.decode_id(0x0D050840)["msg"] == "FURNACE_VOLTAGE_DIAG"
        assert m.decode_id(0x14620100)["msg"] == "SC_ASSIGNMENT"
        assert m.decode_id(0x06081000)["msg"] == "LEVEL1_DIAG_MODE_CMD"
    finally:
        m.SC_MID_ASSIGNMENTS.clear(); m.SC_MID_ASSIGNMENTS.update(saved[0])
        m.BROADCAST_MID_ASSIGNMENTS.clear(); m.BROADCAST_MID_ASSIGNMENTS.update(saved[1])
        m.UIG_MID_ASSIGNMENTS.clear(); m.UIG_MID_ASSIGNMENTS.update(saved[2])
        m.DIAG_MID_ASSIGNMENTS.clear(); m.DIAG_MID_ASSIGNMENTS.update(saved[3])
        m._rebuild_name_maps()
