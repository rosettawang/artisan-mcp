# artisan-mcp

**Licence: AGPL-3.0.** Not a choice — this work derives from
[Artisan](https://github.com/artisan-roaster-scope/artisan), which is AGPLv3.
`artisan_mcp/protocol.py` reimplements the Kaleido framing read out of
`artisanlib/kaleido.py`, so the whole thing inherits that licence. If you run a
modified version where others interact with it over a network, AGPL §13 obliges
you to offer them the source.


An MCP server that lets Claude read a live roast and drive the heater, fan and
drum on a Kaleido roaster, while Artisan keeps recording the profile as usual.

## Read this first

This drives a machine that holds a kilo of coffee at 200 °C. Software in the heat
path can scorch a batch, and heat with no airflow is a fire risk. The design
assumes an operator is standing at the roaster the whole time.

Three properties are deliberate, not incidental:

- **Writes are refused until armed.** `roast_arm` opens a time-boxed window.
  Reads never need arming.
- **Limits are hard.** They live in `~/.artisan-mcp/limits.json` and are enforced
  in the daemon, below the MCP layer, so no prompt can talk past them.
- **Expiry does not touch the machine.** When an arm window lapses the heater and
  fan stay put, the way a physical dial would. Set `on_expiry` to `"idle"` if you
  would rather it cut heat. Use `emergency_stop` to actually stop.

Everything the bridge does is appended to `~/.artisan-mcp/audit.log`.

## Wire capture

Every frame in both directions is appended to `~/.artisan-mcp/frames.jsonl`, one
JSON object per line, tagged with who sent it:

```
{"t":1786…,"mono":12.34,"dir":"out","source":"artisan","frame":"{[RD A0]}"}
{"t":1786…,"mono":12.36,"dir":"in","source":"machine","frame":"{0,BT:210.5,AH:1}"}
{"t":1786…,"mono":98.10,"dir":"out","source":"bridge","frame":"{[AH 0]}"}
```

`source` is the whole point. Every roast on this machine dies in a 160–169 °C
band with `AH` going to 0, and the capture is what distinguishes *Artisan sent
`{[AH 0]}`* from *the machine volunteered `AH:0`* — which decides whether the cut
is overridable in software at all. See `specs/heat-cutoff-override.html`.

Capped at 32 MB with one rollover to `frames.jsonl.1`; a 20-minute roast is a few
thousand lines. Disable with `--no-frame-log`. Capture failures are swallowed and
counted, never raised — a full disk must not interrupt a roast. `roast_status`
reports `frame_capture` so you can confirm it is recording before you charge.

## How it works

Artisan can reach a Kaleido machine over serial *or* over WebSocket — device 138
with `kaleidoSerial` off. The bridge takes the WebSocket side and holds the serial
port itself:

```
  Artisan  ──ws://127.0.0.1:8765/ws──▶  bridge daemon  ──serial──▶  roaster
                                            │
                                    unix socket (JSON lines)
                                            │
                                       MCP server  ──stdio──▶  Claude
```

Every frame Artisan sends is relayed untouched, so Artisan behaves exactly as it
does on a direct serial link — same driver, same control buttons, same extra
devices. Because the traffic passes through, the bridge gets a live view of the
roast for free and can slip its own commands in between Artisan's polls.

The daemon is a **separate long-lived process** on purpose. An MCP server lives
and dies with the Claude session; a roast is 15 minutes of hot coffee. Restarting
Claude must not drop the machine connection.

### Protocol

Taken from `artisanlib/kaleido.py` in the Artisan source (v4.2.x):

- requests: `{[TAG]}\n` or `{[TAG VALUE]}\n`
- responses: `{<sid>,<var>:<value>,...}`, newline terminated
- the low 4 bits of `sid` carry a roast event: 1 CHARGE, 2 TP, 3 DRY END,
  4 FC START, 5 FC END, 6 SC START, 7 SC END, 8 DROP, 9 COOL
- actuators: `HP` heater %, `FC` fan %, `RC` drum %, `TS` PID setpoint, `AH` machine PID

## Setup

### 1. Start the daemon

Simulator — no hardware, nothing to burn. Do this first:

```bash
~/Documents/artisan-mcp/bridge --simulate
```

Real roaster:

```bash
~/Documents/artisan-mcp/bridge
```

Defaults to `/dev/cu.usbserial-0001` at 57600 baud. Override with
`--serial-port`, `--baudrate`, `--ws-port`. Artisan must be closed, or at least
disconnected, when the daemon claims the serial port — two processes cannot share
it.

### 2. Point Artisan at the bridge

In Artisan: **Config ▸ Device ▸ Kaleido**, switch from serial to network and set

| field | value |
|-------|-------|
| host  | `127.0.0.1` |
| port  | `8765` |

Artisan connects to path `/ws`, which is what the daemon serves. Nothing else
changes — device stays *Kaleido BT/ET* (138).

To go back to normal, set Kaleido back to serial. Nothing about your Artisan
install is modified by any of this.

### 3. Roast event marking (optional)

`mark_roast_event` works by setting the event bits Artisan reads out of `sid`.
Artisan ignores those unless you enable the corresponding flags under
**Config ▸ Device ▸ Kaleido** — they ship off, because these machines report event
flags inconsistently. Leave them off and events still land in the bridge's own
log; turn them on if you want Claude to be able to mark CHARGE and DROP.

## Tools

| tool | effect |
|------|--------|
| `roast_status` | temperatures, RoR, heater/fan/drum, Artisan link, arm state, limits |
| `roast_arm` | open a write window (minutes, capped by `max_arm_minutes`) |
| `roast_disarm` | refuse further writes; machine untouched |
| `set_heater` | heater %, subject to max, step limit, airflow interlock, temp ceilings |
| `set_fan` | fan %, cannot go below the interlock floor while hot |
| `set_drum` | drum % |
| `set_machine_pid` | hand heater control to the machine's own PID, with setpoint |
| `emergency_stop` | heater 0, fan 100, PID off — works even disarmed |
| `mark_roast_event` | queue CHARGE/DRY_END/FC_START/DROP/... for Artisan |
| `simulator_charge` | drop simulated beans; simulator only |

## Limits

`~/.artisan-mcp/limits.json`, read at daemon start:

| key | default | meaning |
|-----|---------|---------|
| `heater_max` | 85 | never command more heater than this |
| `heater_max_step` | 25 | largest single heater jump, in points |
| `fan_min` | 15 | fan floor once the heater is up |
| `fan_interlock_heater` | 20 | heater % above which `fan_min` applies |
| `drum_min` | 10 | drum floor while the heater is on |
| `bt_ceiling_c` | 250 | refuse *added* heat at or above this BT |
| `et_ceiling_c` | 300 | refuse *added* heat at or above this ET |
| `max_arm_minutes` | 45 | longest arm window |
| `on_expiry` | `hold` | `hold` leaves the machine alone, `idle` cuts heat |

Temperature limits are Celsius. The bridge converts from the machine's unit
(Artisan sends `TU`) before checking, so they hold whether you roast in C or F.

## Troubleshooting

```bash
~/Documents/artisan-mcp/doctor
```

Checks, in the order these things actually break: the device node exists, nothing
else holds the port, the port opens, the port *accepts configuration*, and the
machine answers a ping. It prints the fix for the first failure.

The one worth knowing about is **"the port refuses configuration"** —
`tcsetattr` returning `EINVAL`. That is the USB adapter or its driver wedged, not
a settings problem: `stty -f /dev/cu.usbserial-0001 57600` fails identically, so
no software can work around it. Unplug the USB cable, wait five seconds, plug it
back in. If that fails, power-cycle the roaster and replug.

## Tests

```bash
cd ~/Documents/artisan-mcp
.venv/bin/python tests/test_bridge.py   # protocol, interlocks, relay, injection
.venv/bin/python tests/test_mcp.py      # real MCP stdio client through to simulator
```

`tests/fake_artisan.py` reimplements Artisan's Kaleido handshake and polling loop,
so the relay is tested against the same frame sequence the real app produces.

## Limitations

- Tested end to end against the simulator and against `fake_artisan.py`. It has
  **not** been run with the real Artisan app or a real roaster attached.
- The simulator's thermal constants are plausible, not measured. Do not read
  roast advice out of simulated curves.
- Injected command responses are not forwarded to Artisan, to avoid interfering
  with the variable it is awaiting. Artisan picks up new values on its next poll,
  typically within a second.
- One Artisan connection at a time is assumed.
- Event flags are only as trustworthy as the machine. The flag lives in the low 4
  bits of `sid`, so a machine that reports, say, `sid=1` on every poll reads as a
  continuous CHARGE. The bridge de-duplicates repeats in its own log, but this is
  exactly why Artisan ships these flags disabled — check `roast_status.events`
  against reality before trusting them.
- No profile following or automatic roast curve targeting. Claude decides what to
  do from `roast_status`; the bridge only carries out single bounded changes.

## Attribution

The Kaleido wire protocol in `artisan_mcp/protocol.py` — the `{[TAG VALUE]}`
request framing, the `{<sid>,<var>:<value>}` response format, the int/str/float
variable classes and the roast-event bits in `sid` — was derived by reading
`artisanlib/kaleido.py` in [Artisan](https://github.com/artisan-roaster-scope/artisan)
v4.2.x, © the Artisan team, maintained by Marko Luther. Artisan is AGPLv3 and so
is this.

Nothing here is endorsed by or affiliated with the Artisan project, and no code
was copied verbatim: the framing was reimplemented from reading it, and the tests
pin the exact byte sequences so the two cannot drift silently.

## Scope, honestly

This was written for **one** roastery and **one** machine — a Kaleido reporting
`sid=0`, no `SN`, no `HS`, and a temperature unit it will not report. Several
design decisions follow from those facts and are wrong for other machines. It has
driven that roaster read-only; **no write has ever been sent to physical
hardware.** Treat it as a worked example rather than a product.
