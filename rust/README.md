# nvr-server: Rust runtime for large plants

The Python server works well up to about 10k–20k notifications per second. `nvr-server` is a port of its runtime to Rust (async-opcua 0.19) for plants of 100k to 1M tags. It also keeps a few minutes of raw history in memory, so clients that reconnect can read back what they missed with HistoryRead.

The plant model still comes from Python (`simulator/plant.yaml` via `simulator/plant.py`). This keeps tag names, NodeIds, ranges and base values the same as in the Python server, the P&IDs and the DEXPI exports. `tools/export_plant.py` writes that model as JSON, and the Rust server loads it.

## How to run

You need Rust (stable, 1.80 or later) and the Python environment from the main README. Run these commands from the repository root, in PowerShell.

1. Export the plant model. Do this once, and again whenever `plant.yaml` changes. `--trains` sets the size: 1 gives 1,057 tags, 100 gives about 106k, and 1000 gives about 1.06M.

   ```powershell
   .\.venv\Scripts\python.exe tools\export_plant.py --trains 100 --out plant-100.json
   ```

2. Build the server and the load client. Do this once, and again after code changes.

   ```powershell
   cargo build --release --manifest-path rust\Cargo.toml
   ```

3. Start the server:

   ```powershell
   .\rust\target\release\nvr-server.exe --plant plant-100.json --port 4840
   ```

Clients connect to `opc.tcp://127.0.0.1:4840/` with anonymous login, either with security None or with Basic256Sha256 and SignAndEncrypt. The server accepts any client certificate; the client must trust the server's, `pki/own/cert.der`. Press Ctrl+C to stop the server. Add `--host 0.0.0.0` to accept connections from other machines.

The endpoint has no `/opcua/` path, unlike the Python server's `opc.tcp://127.0.0.1:4840/opcua/`. A client still using `/opcua/` is rejected with `BadTcpEndpointUrlInvalid`.

On first start the server creates a self-signed certificate in a `pki` folder in the directory you start it from, and the load client does the same in `pki-client`. Both folders, and the exported `plant-*.json` files, are in `.gitignore`.

### Useful variants

The full 1M-tag plant, with exception reporting so a client subscribed to every tag keeps up, and without metadata to save about 4.6 GB of memory:

```powershell
.\.venv\Scripts\python.exe tools\export_plant.py --trains 1000 --out plant-1000.json
.\rust\target\release\nvr-server.exe --plant plant-1000.json --deadband 0.5 --no-metadata
```

Keep 1 hour of history instead of 10 minutes (about 12 bytes per stored value, capped by `--history-mb`):

```powershell
.\rust\target\release\nvr-server.exe --plant plant-100.json --history-s 3600 --history-mb 8192
```

See all options:

```powershell
.\rust\target\release\nvr-server.exe --help
```

Load test client, run from a second terminal while the server is running:

```powershell
.\rust\target\release\nvr-load.exe --plant plant-100.json --url opc.tcp://127.0.0.1:4840/ subscribe --secs 60
```

## Options

The export step takes `--trains` and its own `--seed`, which picks the plant's base values. Keep that seed at 42 to match the Python server. The server takes the rest:

| Option | Default | |
|---|---|---|
| `--plant` | | JSON from `tools/export_plant.py` |
| `--host`, `--port` | 127.0.0.1, 4840 | |
| `--fast-ms`, `--slow-s`, `--lab-s` | 1000, 10, 3600 | update rates, as in the Python server |
| `--faults`, `--fault-duration` | 0.01, 600 | sensor faults |
| `--no-alarms`, `--upsets-per-hour`, `--messages-per-hour` | 20, 15 | alarms and events; rates per 1000 alarm tags |
| `--seed` | 42 | simulation random seed |
| `--no-metadata` | | leave out EURange, EngineeringUnits, state texts and the HA configuration |
| `--deadband` | 0 | exception reporting in % of range (see below) |
| `--history-s`, `--history-mb` | 600, 4096 | in-memory history window and memory cap |
| `--history-max-values` | 1000000 | most values one HistoryRead call returns over all its nodes (about 30 bytes each); the rest comes with continuation points |
| `--stats-s` | 10 | status line interval |

Logging uses `RUST_LOG` (default `info,opcua=warn`).

## What is the same as the Python server

* **Address space.** Same NodeIds, browse names, display names and descriptions, and the same tree: Objects → plant → areas → units → equipment → tags. Variables are AnalogItemType with EURange and EngineeringUnits (UNECE codes), or TwoStateDiscreteType with Running/Stopped texts. Setpoints are writable and have a HA Configuration with Stepped = true.
* **Simulation.** The same model as `simulator/signals.py`: sensors (drift, daily cycle, noise), PI loops with operator setpoint steps and disturbances, valve position feedback, equipment trips and gating, calculated tags (the `expr:` formulas, evaluated by a small built-in parser), lab samples with their own sample times, and faults (bad, stuck, uncertain, spike) with OPC UA status codes. Client setpoint writes go to the loop.
* **Publishing.** Fast tags every tick, slow tags every `--slow-s`, setpoints and status on change, lab values when a new sample arrives. Only changed values are published.
* **Alarms and events.** Limit alarms (HH/H/L/LL with deadband) as ExclusiveLimitAlarmType, sensor-failure and trip conditions as AlarmConditionType, simulated acknowledgement, process upsets, and warnings and messages as BaseEventType. Events are raised on the equipment, unit, area, plant and Server objects, with the same message texts and severities.

The random number streams differ from numpy's, so individual values differ between the two servers. Rates and distributions are the same.

## What is new

* **History.** Every published value is kept in memory for `--history-s` seconds, at about 12 bytes per sample. HistoryRead supports ReadRawModifiedDetails (raw only): forward and backward, `numValuesPerNode` with continuation points, start inclusive and end exclusive. Lab values are found by their sample time. Setpoints are stepped, so a client that only needs the value at the start of a gap should read the value before it.
* **History replies fit the client.** A HistoryRead returns at most `--history-max-values` values in total (about 30 MB at the default), also when the client asks for every value (`numValuesPerNode` 0). The remaining values come with continuation points, as Part 11 allows. Without this, a wide read with no limit gave `BadResponseTooLarge` on clients that accept 64 MB messages. Clients must follow continuation points; lower the value for clients with a smaller message size. A call may name up to 100,000 nodes, and the server keeps up to 200,000 continuation points per session, so every node a call does not finish gets one.

  Backfill only covers the history window (`--history-s`, default 600 s): after a longer outage, only its last 10 minutes come back. Each extra 10 minutes on a 100k-tag plant costs about 530 MB.
* **Exception reporting.** `--deadband 0.5` publishes an analog value only after it has moved 0.5 % of its range since the last published value, like a DCS or historian with exception reporting. Setpoints, status, lab values and quality changes are always published. This cuts a 1M-tag plant from about 770k to about 240k changes per second.

* **Supervisory control.** For programs that write setpoints, such as a controller in a historian, the object `NVR.DCS` holds the control system's side of the link. The Python server does not have it.

  | Tag | Type | |
  |---|---|---|
  | `FromDcs` | UInt32 | Counts up every second |
  | `ToDcs` | UInt32, writable | The controller returns the number from `FromDcs` |
  | `Count`, `Toggle` | UInt32, Boolean, writable | For a controller that only counts, or only changes a bit |
  | `Remote` | Boolean, writable | True: the controller may write. False: the operators have the loops |
  | `Lost` | Boolean | No sign of life for 30 s |

  A change of `ToDcs`, `Count` or `Toggle` is a sign of life. After 30 s without one, `Lost` goes true and `Remote` goes false. `Remote` never goes back by itself: an operator sets it, and only while the controller is alive. It is a signal, not a lock, so setpoints can still be written in local. The server starts in local.

  Type commands in the server's window to be the operator: `remote`, `local`, `stall` (`FromDcs` stands still, as when the DCS program has stopped), `run`, and `dcs` (print the tags).

## Measured (i7-10850H, 6 cores, 32 GB, Windows)

Plant with `--trains 1000`: 1,057,000 tags, 140,000 equipment, 102,000 loops.

| | |
|---|---|
| Startup | 1 s JSON + 15 s address space (5 s with `--no-metadata`) |
| Memory, no clients | 7.9 GB (3.3 GB with `--no-metadata`), plus history |
| Simulation | about 70 ms per 1 s tick, all tags |
| Changes | about 770k/s without deadband, about 240k/s with `--deadband 0.5` |
| One client subscribed to all 1,057,000 tags, `--deadband 0.5` | about 240k notifications/s delivered, about 1 s average latency at 1 s publishing; tick about 400 ms of 1000 |
| Same, without deadband | the server publishes about 770k/s, the client receives about 590k/s and falls behind: too much for one client and one server at 1 s |
| Reconnect backfill, 1,057,000 tags, `--deadband 0.5`, 50 s gap | 10.7M values read back in 62 s (1057 HistoryRead calls of 1000 nodes), all Good |
| Reconnect backfill, 200,000 tags, no deadband, 50 s gap | 5.4M values in 7–8 s (about 700k values/s, continuation points every 20 values); every tick covered except values that were not published (stuck or bad sensors, stopped equipment, outputs at 0/100 %) |
| History | about 12 bytes per sample: 10 min at 240k changes/s ≈ 1.7 GB |

The server never missed a tick in these runs. With 1M monitored items, publishing costs about 1 µs per notification on one thread. That makes roughly 1M notifications per second the ceiling of one server process.

For a full 1M-tag subscription at 1 s, use `--deadband`, a longer `--fast-ms`, or split the plant over several servers. To split, export separate plants per area or train.

## Load test client

`nvr-load` subscribes to the plant's tags (NodeIds from the same JSON) and reports notifications/s, latency per subscription and status codes. In `backfill` mode it disconnects, reconnects, reads the gap with HistoryRead and checks that the gap is closed:

```powershell
.\rust\target\release\nvr-load.exe --plant plant-1000.json --url opc.tcp://127.0.0.1:4840/ subscribe --secs 60
.\rust\target\release\nvr-load.exe --plant plant-1000.json --url opc.tcp://127.0.0.1:4840/ --tags 200000 backfill --rounds 3 --gap 30 --per-node 20
```

## Patched async-opcua-nodes

`vendor/async-opcua-nodes` is async-opcua-nodes 0.19.0 (MPL-2.0) with two event-filter fixes. Search for "nvr-server patch" to find them.

* **Comparisons.** Upstream `Equals` and `InList` compare only numbers. Filtering on `EventType` never matched, so clients like python asyncua received no alarms when they subscribed to AlarmConditionType.
* **Select clauses.** An invalid select clause is now returned as a null field instead of being dropped. Before, event field lists were shorter than the select clauses, and clients that index fields by position failed.

Both are good candidates to report upstream.
