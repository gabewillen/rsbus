# Lennox RSBus Live Protocol Map (SL280UH090V60C-03 + iComfort 49W95)

This document records the wire-verified RSBus protocol map captured via the
Raspberry Pi 2-CH CAN HAT bidirectional bridge (`tools/bridge.py --bidirectional`)
in `captures/bridge-session-20261202.log` and earlier Sep 26–27 captures.

## 1. Physical Bus & Nodes

- **Bitrate / Timing:** `40000 bit/s`, `sample-point 0.85` (MCP2515 @ 8 MHz CAN clock / 16 MHz crystal)
- **Split-bus bridge mapping:**
  - **`can0` — Thermostat (iComfort Touch `49W95`, S/N `A111E00686`)**
    - Device Designator (DD): `0x00100001`
    - Hosts three logical RSBus Equipment Types (ET):
      - `0x00` — Subnet Controller (aSC / System)
      - `0x40` — Zone / Thermostat Controller
      - `0x70` — User Interface (UI)
  - **`can1` — Furnace (Lennox `SL280UH090V60C-03`, S/N `5914J33465`, FW `1.50`)**
    - Device Designator (DD): `0x0033B7A6`
    - Equipment Type (ET): `0x10` (Gas Furnace)
    - Control board: `103130-03` (`A S9232F2002 1`), MCU `AT90CAN64`, nominal `90.0 kBTU/h`, blower `450–2350 CFM`.

> **Usage with `rsbus monitor`:**
> ```bash
> uv run python -m rsbus monitor --iface can0 --message-map examples/lennox-sl280uhv-map.json
> ```

---

## 2. Confirmed 29-Bit Arbitration ID Layouts

### Class 3 — Broadcast / Telemetry / Demand / Alarms (`bits 28..26 = 0b011`)

Confirmed against the device's own `0x076E0000` diagnostic descriptor table and
live alarm captures:

| Bits | Width | Field | Meaning |
|---|---|---|---|
| `28..26` | 3 | `class` | `0b011` (3) |
| `25` | 1 | `AL` | Alarm flag: `0` for normal broadcasts (`0x0C`/`0x0D`), `1` for alarms (`0x0E`/`0x0F`) |
| `24..12` | 13 | `C3MID` | Broadcast Message ID (`0x0000..0x1FFF`). When `AL=1`: `bit 22` = cleared (`1`) vs active (`0`), `bits 21..12` = 10-bit Lennox Alert Code |
| `11` | 1 | `AS` | All Subnets flag (`0x800`) |
| `10..2` | 9 | `src_et` | Source Equipment Type (`0x00` SC, `0x10` Furnace → `0x040`, `0x40` Zone → `0x100`, `0x70` UI → `0x1C0`) |
| `1..0` | 2 | `SS` | Source Subnet (`0`) |

### Class 1 — UI / Gateway (`bits 28..26 = 0b001`)

`ID25..18 = C1MID (8)`, `ID17 = TP (ISO-TP flag)`, `ID16..8 = ET (9)`, `ID7..4 = UIID (4)`, `ID3..2 = SS (2)`, `ID1..0 = DS (2)`.

### Class 5 — Subnet Controller / Config (`bits 28..26 = 0b101`)

`ID25..14 = C5MID (12)`, `ID13 = TP (ISO-TP flag)`, `ID12..4 = ET (9)`, `ID3..2 = SS (2)`, `ID1..0 = DS (2)`.

---

## 3. FIG. 15 Service Demand Commands (`can0 → can1`)

The thermostat drives furnace heating, cooling, blower, and humidifier demand via
Class 3 broadcasts with `C3MID = 0x022x`, `AS = 1`, `src_et = 0x00`:

| Service | Arb ID | `C3MID` | Payload (`5 bytes`) | Observed Live Values |
|---|---|---|---|---|
| **Blower / Fan** | `0x0C220800` | `0x0220` | `[mode] [pct*2] 00 00 00` | Test: `02 C8 00 00 00` (100%) / `02 00...` (0%); Normal Fan On: `04 C8 00 00 00` → **1125 CFM** |
| **Heating** | `0x0C221800` | `0x0221` | `[mode] [pct*2] 00 00 00` | Stage 1: `02 8C 00 00 00` (**70%**); Stage 2: `02 C8 00 00 00` (**100%**) |
| **Cooling** | `0x0C224800` | `0x0224` | `[mode] [pct*2] 00 00 00` | Stage 1: `02 86 00 00 00` (**67%**, 1075 CFM); Stage 2: `02 C8 00 00 00` (**100%**, 1600 CFM) |
| **Humidifier** | `0x0C225800` | `0x0225` | `[mode] [pct*2] 00 00 00` | Test: `02 C8 00 00 00` (**100%**, 1125 CFM, relay flag `0x88`) |

- **Byte 0 (`mode`):** active system state — `0x02` = Test Mode, `0x04` = Normal Operational Mode.
- **Byte 1 (`pct*2`):** requested capacity in `0.5%` increments (`0x00` = 0%, `0x86` = 67%, `0x8C` = 70%, `0xC8` = 100%).

---

## 4. Periodic Status & Sensor Broadcasts

| Arb ID | Dir | `C3MID` | Payload & Confirmed Fields |
|---|---|---|---|
| `0x0C080000` | `can0 → can1` | `0x0080` | **aSC Heartbeat** (every 60 s): `[DD: 4B]` (`00100001`) |
| `0x0C008000` | `can0 → can1` | `0x0008` | **System Clock** (every 60 s): `[epoch_s: 4B] [flags: 1B]`; increments by `+60` (`0x3C`) every 60 s |
| `0x0C1AA800` | `can0 → can1` | `0x01AA` | **aSC Change State**: `[DD: 4B] [0x80 \| new_mode] [prev_mode]` (`0x01`=Setup/Config, `0x02`=Test, `0x04`=Operational) |
| `0x0C200000` | `can0 → can1` | `0x0200` | **SC Status** (`ET 0x00`, 4 B): `[mode] 7F [service_bits] [active]` (`0101`=Blower, `0201`=Heat, `1001`=Cool) |
| `0x0C200900` | `can0 → can1` | `0x0200` | **Thermostat / Zone Status** (`ET 0x40`, 8 B, every 30 s): `[mode] 7F 00 00 [temp_hi temp_lo] [aux] [rh%]` — Indoor Temp = `(uint16(bytes[4:6]) >> 4) / 16.0` °F (`0x4714` → **71.1°F**), Humidity = `bytes[7]` (`0x3E` = **62%**) |
| `0x0C2009C0` | `can0 → can1` | `0x0200` | **UI Status** (`ET 0x70`, 4 B): `[mode] 7F 00 10` |
| `0x0C200840` | `can1 → can0` | `0x0200` | **Furnace Status** (`ET 0x10`, 7 B): `[mode] 7F [heat_rate*2] [cfm_hi cfm_lo] [relay_flags] [delay_bits]` — `relay_flags`: `0x80`=idle/blower, `0x81`=Cool 1 (Y1), `0x83`=Cool 2 (Y1+Y2), `0x88`=Humidifier; bit 49 = Auto-start Delay, bit 54 = Blower Off Delay |
| `0x0C300040` | `can1 → can0` | `0x0300` | **Outdoor Temperature** (2 B): Q12.4 signed °F (`raw / 16.0`), `0x8000` = Open |
| `0x0C305840` | `can1 → can0` | `0x0305` | **Discharge Air Temperature** (2 B): Q12.4 signed °F (`raw / 16.0`), `0x8000` = Open |

---

## 5. Level 1 Diagnostic Mode & 28-Field Furnace Telemetry Schema

Entering Furnace Level 1 Diagnostics sends `0x06081000` (`can0 → can1`):
`[DD: 0033B7A6] [0x80=enable / 0x00=disable]`.

The thermostat queries `0x07640000` and receives 36 ISO-TP field descriptors on
`0x076E0000` (`[0000] [C3MID: 2B] [label_id: 2B] [bit_offset: 1B] [bit_len: 1B] [type: 1B] [unit/enum...]`),
which match the 28 displayed SL280UHV diagnostics 1-to-1:

### `0x0D010840` (`C3MID 0x1010`, 7 bytes) — Ignition, Switches & Flame

| Bit / Byte | Field | Encoding / Observed |
|---|---|---|
| bit 1 | Flame Sense | `0` = No Flame, `1` = Flame |
| bit 2 | High Pressure Switch | `0` = Open, `1` = Closed |
| bit 3 | Low Pressure Switch | `0` = Open, `1` = Closed |
| bit 5 | Primary Limit Switch | `0` = Open, `1` = Closed (normal idle `0x06` has bits 5 & 6 set) |
| bit 6 | Rollout Switch | `0` = Open, `1` = Closed |
| bit 7 | Gas Valve | `0` = Off, `1` = On |
| bit 13 | G - Input | `0` = Off, `1` = On |
| bit 18 | Trial For Ignition | `0` = Off, `1` = On (byte 2 = `0x20`) |
| bit 19 | Ignition Stabilization | `0` = Off, `1` = On (byte 2 = `0x10`) |
| bit 20 | HSI Warm-up | `0` = Off, `1` = On (byte 2 = `0x08`) |
| bit 21 | Interpurge | `0` = Off, `1` = On (byte 2 = `0x04`) |
| bit 22 | Postpurge | `0` = No, `1` = Yes (byte 2 = `0x02`) |
| bit 23 | Prepurge | `0` = No, `1` = Yes (byte 2 = `0x01`) |
| bytes 3–4 | Flame Current | `uint16 / 16.0` µA |
| byte 5 | Time Left - Auto Restart | `uint8` minutes |
| byte 6 (hi nibble) | Recycle Counter | `uint4` (observed `0 → 1` on failed ignition with gas off) |

### `0x0D030840` (`C3MID 0x1030`, 6 bytes) — Indoor Blower Telemetry

| Bytes | Field | Encoding / Observed |
|---|---|---|
| `0..1` | Indoor Blower RPM | `uint16` (`0x034E` = 846 RPM @ 1125 CFM; `0x047B` = 1147 RPM @ 1600 CFM) |
| `2` | Indoor Blower Power | `uint8 * 0.5` % (`0x30` = 24%, `0x37` = 27.5%, `0x87` = 67.5%) |
| `4..5` | Motor / Bus Raw | `uint16` (drops under motor load: `0x14E6` idle → `0x1233` @ 1147 RPM) |

### `0x0D050840` (`C3MID 0x1050`, 6–8 bytes) — Electrical Voltages (`Q12.4 = raw / 16.0`)

| Bytes | Field | Live Verified Reading |
|---|---|---|
| `0..1` | Line Voltage | `0x0728 / 16` = **114.5 V** (dips to `0x0708` = 112.5 V during HSI) |
| `2..3` | 24VAC Voltage | `0x01B3 / 16` = **27.2 V** (dips to `0x0189` = 24.6 V when gas valve energizes) |
| `4..5` | Igniter Voltage | `0x0000` idle → `0x0710 / 16` = **113.0 V** during Trial For Ignition |
| `6..7` | Neutral Voltage *(if present)* | `uint16 / 16.0` V (`0.0 V`) |

---

## 6. Component Test Control (`0x076x` / `0x0772`)

- **`0x07720000`** (ISO-TP): Lists the 6 available Test IDs: `0098`, `0096`, `00A2`, `0095`, `009D`, `009B`.
- **`0x076C0000`** (`can0 → can1`): 8-byte selection bitmask (`8000...` = Test 1 only; `FC00...` = Test All 6).
- **`0x07600000`** / **`0x07680000`**: Step start/stop announcements:
  - `0x0098` = Blower
  - `0x0096` = Cooling - 1st Stage
  - `0x00A2` = Cooling - 2nd Stage (`C2 - A1600`)
  - `0x0095` = Heat - 1st Stage
  - `0x009D` = Heat - 2nd Stage
  - `0x009B` = Humidifier (`A1125`)

---

## 7. Alarms & Alarm Log Retrieval

### Real-Time Class 3 Alarm Frames (`AL = 1`, `0x0E...` / `0x0F...`)

`alert_code = (arb_id >> 12) & 0x3FF`, `cleared = bool((arb_id >> 22) & 1)`:

| Arb ID | Dir | Alert Code | State | Meaning |
|---|---|---|---|---|
| `0x0E40B000` | `can0 → can1` | `11` (`0x00B`) | Set/Updated | Missing Outdoor Unit / Device |
| `0x0E820000` | `can0 → can1` | `32` (`0x020`) | Active | System configuration/companion alert |
| `0x0EC69840` | `can1 → can0` | `105` (`0x069`) | Active | Device communication problem |
| `0x0E8781C0` | `can0 → can1` | `120` (`0x078`) | Active | Unresponsive device (target ET in payload bytes 5–6, e.g. `0200`) |
| `0x0E47C040` | `can1 → can0` | `124` (`0x07C`) | Active | Active SC communication problem |
| `0x0F0E5840` | `can1 → can0` | `229` (`0x0E5`) | Set | Ignition on High Fire / Ignition Retry (gas off) |
| `0x0F4E5840` | `can1 → can0` | `229` (`0x0E5`) | Cleared | Alert 229 cleared |

- **Acknowledge / Dismiss:** `0x07880000` (`[alert_code: 2B] 48 00...` → `08 00...`) + `0x0C090800` (`[alert_code: 2B] 08 00...`).
- **Alarm Log Retrieval:** `0x0654xx00` (count req) → `0x0650xx00` (count resp); `0x0648xx00` (record index req) → `0x0646xx00` (ISO-TP **23-byte** alarm record: `[idx] [flags] [code] [start_ts: 4B] [last_ts: 4B] ... [clear_ts: 4B]`).

---

## 8. SL280UH090V60C-03 Parameter Catalog (Class 5 `0x148A`/`0x14A2` & Class 1 `0x0700`/`0x0702`/`0x070A`)

- **Class 5 Assignment:** `0x14620100` (`SC_ASSIGNMENT`, `can0 → can1`) → `0x14600100` (`DEVICE_ASSIGNMENT_ACK`, `can1 → can0`).
- **Parameter Write:** `0x070A1000` (`can0 → can1`, `[len] [et: 2B] [param_id: 2B] [value]`) → `0x06021000` (`can1 → can0`, ACK).

### Decoded Furnace Configurable Parameters (`0x07021000` & `0x14A22100`)

| Param ID | Current Value | Allowed Range / Step | Meaning |
|---|---|---|---|
| `0x0001` | `90 s` (`0x5A`) | `60..180 s`, step `10` | Heating Blower Off Delay |
| `0x0002` | `30 s` (`0x1E`) | `15..45 s`, step `5` | Heating Blower On Delay |
| `0x0003` | `30 s` (`0x1E`) | `0..30 s`, step `2` | Cooling Blower On Delay |
| `0x0004` | `2 s` (`0x02`) | `0..10 s`, step `1` | Cooling Blower Off Delay |
| `0x0005` | `45` (`0x2D`) | `0..60`, step `5` | Interstage / Delay Timer |
| `0x0006` | `0` (`0x00`) | `0..30`, step `5` | Delay Timer |
| `0x0008` | `1100 CFM` (`0x044C`) | `900..1350 CFM`, step `25` | Low Heat Airflow |
| `0x0009` | `1200 CFM` (`0x04B0`) | `975..1500 CFM`, step `25` | High Heat Airflow |
| `0x000C` | `1600 CFM` (`0x0640`) | `450..2350 CFM`, step `25` | High Cool Airflow |
| `0x000D` | `1075 CFM` (`0x0433`) | `450..2350 CFM`, step `25` | Low Cool Airflow |
| `0x000F` | `1600 CFM` (`0x0640`) | `450..2350 CFM`, step `25` | High Dehumidification / Cool Airflow |
| `0x0010` | `1075 CFM` (`0x0433`) | `450..2350 CFM`, step `25` | Low Dehumidification / Cool Airflow |
| `0x0012` | `"Furnace"` | ASCII string | Device Name |
| `0x0013` | `1125 CFM` (`0x0465`) | `450..2350 CFM`, step `25` | Continuous Fan Airflow |
| `0x0014` | `1125 CFM` (`0x0465`) | `450..2350 CFM`, step `25` | Humidifier Airflow |
| `0x0015` | `70.0%` (`0x8C`) | `60..80%`, step `1%` | Low Heat Firing Rate |
| `0x0023` | `48.0 kBTU/h` (`0x0300`) | `30..80 kBTU/h`, step `1` | Outdoor Unit Capacity (written in Setup) |
| `0x0024` | `67.0%` (`0x86`) | `30..100%`, step `1%` | Stage 1 Cool Capacity (written in Setup) |
| `0x0025` | `1` (`0x01`) | enum | Outdoor Unit Stage / Accessory Config (written in Setup) |

---

## 9. Thermostat Zone Mode, Setpoints & Humidity (Class 1 `0x0614`/`0x065C`/`0x0644`/`0x066C`)

Even though the furnace itself only consumes capacity demand (`0x0C22x800`), the
49W95's UI (`ET 0x70`) and Zone (`ET 0x40`) modules exchange setpoints, modes,
and humidity controls over the same bus:

| Arb ID | `C1MID` | Payload & Confirmed Fields |
|---|---|---|
| `0x065C0000` | `0x97` | **Zone Mode & Setpoint Command (5 B):** `[00] [heat_sp: 12b Q8.4] [cool_sp: 12b Q8.4] [flags]` |
| `0x06140000` | `0x85` | **Zone Operating State (8 B):** same 5-byte prefix + `[display_temp: 2B Q12.4] [zone_demand_pct*2: 1B]` |
| `0x066C0000` | `0x9B` | **Humidity Setpoint Command (3 B):** `[mode] [humidify_pct*2] [dehumidify_pct*2]` (e.g. `01 56 64` → 43% / 50%) |
| `0x06440000` | `0x91` (`TP=0`) | **Humidity Operating State (8 B):** `[mode] [hum_sp*2] [dehum_sp*2] [aux...] [status_flags]` (`status_flags`: `0x50` idle → `0x52` calling → `0x54` active) |

- **`flags` byte (byte 4 of `0x06140000` / `0x065C0000`):**
  - Bits `7..5` (System Mode): `0` = Off, `1` = Heat, `2` = Cool, `3` = Heat & Cool
  - Bits `4..3` (Fan Mode): `1` (`0x08`) = Auto, `2` (`0x10`) = Circulate, `3` (`0x18`) = On
  - Bits `2..0` (Active Call State): `0` = Idle, `2` = Calling, `4` = Active

---

## 10. Minimal Controller Recipe (for `~/cozy` Replacing the 49W95)

To drive the `SL280UH090V60C-03` directly over RSBus (`40 kbit/s`, `sample-point 0.85`):

1. **Keepalive & Bus Membership (every 60 s):**
   - `0x0C080000`: `[SC_DD: 4B]` (`aSC_HEARTBEAT`)
   - `0x0C008000`: `[epoch_s: 4B] [0x80]` (`SYSTEM_CLOCK`, increments `+60` per minute)
   - Answer `0x0C706040` / `0x0C786040` furnace startup/poll with `0x14620100` (`SC_ASSIGNMENT`, expect `0x14600100` ACK) and `0x0C1AA800` (`SC_CHANGE_STATE` → `0x84` Operational).
2. **Demand Control (immediate on change + refresh every ~60 s while active):**
   - **Blower:** `0x0C220800` `[0x04, pct*2, 0x00, 0x00, 0x00]` (`0xC8` = 100%, `0x00` = Off)
   - **Heat:** `0x0C221800` `[0x04, pct*2, 0x00, 0x00, 0x00]` (`0x8C` = 70% Stage 1, `0xC8` = 100% Stage 2, `0x00` = Off)
   - **Cool:** `0x0C224800` `[0x04, pct*2, 0x00, 0x00, 0x00]` (`0x86` = 67% Stage 1, `0xC8` = 100% Stage 2, `0x00` = Off)
   - **Humidifier:** `0x0C225800` `[0x04, pct*2, 0x00, 0x00, 0x00]` (`0xC8` = 100%, `0x00` = Off)
3. **Optional Live Furnace Diagnostics (Level 1):**
   - Enable: `0x06081000` `[0x00, 0x33, 0xB7, 0xA6, 0x80]` → furnace streams `0x0D010840` (switches/ignition/flame), `0x0D030840` (RPM/power every 5 s), `0x0D050840` (voltages).
   - Disable: `0x06081000` `[0x00, 0x33, 0xB7, 0xA6, 0x00]`.

