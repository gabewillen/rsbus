# Keyboard-driven function captures

`tools/function_capture.py` records both physical CAN interfaces and labels
the portions of the capture that correspond to thermostat actions. It keeps a
single full-session stream and creates a separate stream for every labeled
segment. Each frame includes the receiving interface and, when the tool is
bridging, the forwarding direction.

Run it from the repository root:

```bash
# The existing bridge remains responsible for forwarding.
uv run python tools/function_capture.py

# Or let this process forward can0 <-> can1 while it captures.
uv run python tools/function_capture.py --bridge
```

The interfaces must already be configured at 40 kbit/s with the desired
sample point. The default mapping is `can0` for the furnace side and `can1`
for the thermostat side. Use `--source` and `--dest` to change it.

Press a function key when the action begins and `x` when it ends. Starting a
new function automatically closes the previous segment. Press `n` during a
segment to enter the values shown on the thermostat, for example:

```text
Heating Rate=0%; Blower CFM Demand=1150 CFM; Indoor Blower RPM=820
```

The default keys are:

| Key | Segment |
| --- | --- |
| `i` | idle baseline |
| `p` | power-cycle/startup |
| `e` | setup/discovery |
| `d` | diagnostics |
| `b` | blower test |
| `1` | cooling stage 1 |
| `2` | cooling stage 2 |
| `3` | heat stage 1 |
| `4` | heat stage 2 |
| `o` | stop/off-delay |
| `a` | alerts |
| `c` | custom function; prompts for a name |
| `n` | add displayed values or a note |
| `x` | stop the active segment |
| `q` | stop and quit |

Each run is stored under `captures/thermostat-functions-*`:

```text
session.json
frames.jsonl
errors.jsonl
segments/001-idle-baseline/frames.jsonl
segments/001-idle-baseline/segment.json
```

Keep the emulator disabled while collecting reference captures. The labeled
real-furnace traffic is the reference used to build the emulator response
profiles later.
