# OPC UA Plant Simulation Server

An OPC UA server, written in Python, that simulates a large made-up refinery: the **Nordvik Refinery (NVR)**. It is built for stress testing OPC UA clients. The plant has a realistic ISA-95 style asset tree and thousands of tags that behave like real process data: slowly drifting sensors with noise, PI control loops, calculated values, hourly lab results, equipment trips and failing sensors. It also publishes alarms, warnings and messages as OPC UA events.

The plant size can be scaled from about 1,000 tags to over 100,000.

This is a fork of [flopach/opc-ua-sensor-simulator](https://github.com/flopach/opc-ua-sensor-simulator). The original replayed 3 signals from a Kaggle pump data set; that CSV replay has been replaced by a simulated process.

## Installation

Python 3.10 or newer is required (asyncua 2.x; it also fixes a client connection error on Python 3.14 and later).

```bash
git clone https://github.com/martinlie/opc-ua-sensor-simulator
cd opc-ua-sensor-simulator
pip install -r requirements.txt
python opc-ua-server.py
```

The server listens on `opc.tcp://127.0.0.1:4840/opcua/` (no security). Use `--endpoint opc.tcp://0.0.0.0:4840/opcua/` to accept connections from other machines.

## Asset tree

```
Objects
└── NVR                          Nordvik Refinery            (Plant)
    ├── A10                      Crude                       (Area)
    │   ├── U11                  Crude Distillation          (Unit)
    │   │   ├── 11-H101          Fired heater                (Equipment)
    │   │   │   ├── 11-TIC011_PV Coil outlet temperature     (Tag)
    │   │   │   ├── 11-TIC011_SP
    │   │   │   ├── 11-TIC011_OP
    │   │   │   ├── 11-TI012_PV  Stack temperature
    │   │   │   ├── 11-AI013_PV  Flue gas oxygen
    │   │   │   └── 11-UI016_CV  Thermal efficiency
    │   │   ├── 11-C101          Distillation column
    │   │   ├── 11-P101 … P103   Centrifugal pumps
    │   │   └── 11-S101 … S103   Product sample points (lab values)
    │   ├── U12                  Vacuum Distillation
    │   └── U13                  Desalter
    ├── A20  Conversion          U21 FCC, U22 Hydrocracker, U23 Alkylation
    ├── A30  Treating            U31 Naphtha HDT, U32 Diesel HDT, U33 Sulfur Recovery
    ├── A40  Reforming           U41 Catalytic Reformer, U42 Aromatics Extraction
    ├── A50  Utilities           U51 Steam, U52 Cooling Water, U53 Instrument Air, U54 Flare, U55 Power
    ├── A60  Offsites            U61 Tank Farm, U62 Blending, U63 Loading
    └── A70  Environment         U71 Wastewater Treatment, U72 Emissions Monitoring
```

NodeIds are fixed strings built from the path, for example:

```
ns=2;s=NVR.A10.U11.11-H101.11-TIC011_PV
```

They stay the same across restarts. Unit and equipment base values are seeded per unit, so they don't change when you scale the plant up with `--trains`. Client configurations built against a small plant still work against a large one.

Every variable has a `Description` (with the engineering unit), and by default also the `EURange` and `EngineeringUnits` (UNECE codes) properties of an `AnalogItemType`. Status tags are `TwoStateDiscreteType` with `TrueState`/`FalseState`. Setpoints (`_SP`) have an `HA Configuration` object (`HasHistoricalConfiguration`) with `Stepped = true`, since a setpoint holds its value until changed. It is skipped with `--no-metadata`.

## Tag naming

Tags follow an ISA-5.1 style: `<unit>-<letters><number>_<postfix>`, e.g. `11-FIC036_SP`.

| Postfix | Meaning | Behaviour |
|---|---|---|
| `_PV` | Process value | Sensors: slow random drift around the operating point, white noise, optional 24 h cycle (e.g. cooling water temperature). Status tags (`XS`) are Boolean `_PV`s. |
| `_SP` | Set point | Steady most of the time; an "operator" occasionally steps it. **Writable**: clients can write a new setpoint and the loop follows. |
| `_OP` | Controller output (pådrag), % | Output of a PI controller that drives the loop's `_PV` towards the `_SP` through a first-order process with disturbances. |
| `_CV` | Calculated value | Computed from other tags on the same equipment: hydraulic power, heat duty, LMTD, column ΔP, efficiency, surge margin, bed ΔT, power factor and more. |
| `_LV` | Lab value | Sample-and-hold, updated once per lab interval (default 1 h), staggered across the plant. `SourceTimestamp` is the time the sample was taken, 15–45 min before the result is published. Some lab values follow an online analyzer, e.g. lab density versus online density. |

## Equipment templates

| Template | Prefix | Tags |
|---|---|---|
| Pump | `P` | running status, discharge pressure, motor current, vibration, bearing temperature, flow loop, hydraulic power |
| Compressor | `K` | running status, suction/discharge pressure, discharge temperature, vibration, speed loop, compression ratio, surge margin |
| Column | `C` | top/bottom temperature and pressure, bottom level loop, reflux flow loop, ΔP |
| Heat exchanger | `E` | four temperatures, flow, duty, LMTD |
| Fired heater | `H` | coil outlet temperature loop, stack temperature, O₂, fuel gas, draft, efficiency |
| Drum | `V` | level loop, pressure loop, temperature |
| Reactor | `R` | bed temperatures, ΔP, pressure loop, bed ΔT, WABT |
| Tank | `T` | level, temperature (slow), in/out flow, inventory |
| Sample point | `S` | product flow, online density, lab density, sulfur, flash point |
| Emissions analyzer | `Q` | NOx, SO₂, CO, O₂, corrected NOx (slow) |
| Generator | `G` | breaker status, MW, MVAr, voltage, frequency, current, power factor |

When a pump, compressor or generator trips, its running status goes `False` and its gated signals (current, vibration, discharge pressure, power) drop to zero until it restarts.

Everything lives in [`simulator/plant.yaml`](simulator/plant.yaml): areas, units, the equipment mix per unit, tag templates, ranges, noise, drift and time constants. Edit it to build your own plant.

Loops that drive a control valve also declare the valve's DEXPI class (`valve:`) and fail action (`fail:` FC fail closed, FO fail open, FL fail last). They don't change the simulation; the [P&ID documentation](#pid-documentation) and the [DEXPI export](#dexpi-export) use them:

| Loop | Valve | Class | Fail action |
|---|---|---|---|
| Pump discharge flow (FIC) | FV | `GlobeValve` | FC |
| Column bottom level (LIC) | LV | `GlobeValve` | FC |
| Column reflux flow (FIC) | FV | `GlobeValve` | FO |
| Fired heater coil outlet temperature (TIC) | TV (fuel gas) | `GlobeValve` | FC |
| Drum level (LIC) | LV | `GlobeValve` | FC |
| Drum pressure (PIC) | PV | `ButterflyValve` | FO |
| Reactor pressure (PIC) | PV | `AngleGlobeValve` | FO |

### Detailed units (isolation test bed)

Units with `detailed: true` in `plant.yaml` get more piping and more tags. By default these are `U11` Crude Distillation and `U13` Desalter (sheets `NVR-PID-11-01` and `NVR-PID-13-01`), so isolation and live-connectivity tools have something real to work on:

| Template | Piping (`piping:` section) | Extra tags |
|---|---|---|
| Pump | gate valve on the suction; check valve, gate valve and a vent branch (ball valve, normally closed) on the discharge | `ZI` position of the flow control valve |
| Drum | locked-open gate valve on the inlet; gate valve downstream of the control valves; vent (ball valve, NC) and drain (gate valve, locked closed) on the vessel | `ZI` positions of the level and pressure control valves |

Each manual valve has a class (`GateValve`, `BallValve`, `SwingCheckValve`) and a normal position: `NO` normally open, `NC` normally closed, `LO` locked open, `LC` locked closed (check valves have none). Manual valves are tagged per unit, `11-HV001` and so on; they are documentation only, with no OPC UA tags. Quote the positions in YAML (`position: "NO"`): YAML reads a bare `NO` as `false`.

The `ZI` tags (`tracks: flow` and so on) follow their loop's output with a first-order lag (`stroke`, in seconds) plus a small offset and noise, so a position reading near 0 % or 100 % shows the valve really closed or open. They have no limit alarms. Tags marked `detailed: true` in a template only exist on detailed units.

## Sensor faults

By default 1 % of sensor and lab tags are in a fault at any time (`--faults`). The faults start at random times, last on average 10 min (`--fault-duration`), and are of these types:

| Fault | Published as |
|---|---|
| Sensor failure | `BadSensorFailure`, value null |
| Stuck/frozen | `Good`, value stops changing |
| Inaccurate | `UncertainSensorNotAccurate`, extra noise |
| Spike | `Good`, a single outlier sample |

Calculated values inherit faulty inputs, just as they would in a real control system.

## Alarms and events

The server publishes OPC UA events (Alarms & Conditions style) so clients can be tested against alarm floods and messages. Subscribe to events on the `Server` object (all events) or on the plant, an area, a unit or an equipment object (events from below it). Use `AlarmConditionType` for alarms, or `BaseEventType` to get everything.

| Event | Type | Severity |
| --- | --- | --- |
| Limit alarm LL / L / H / HH on every sensor and loop PV (not on valve positions `ZI`) | `ExclusiveLimitAlarmType` fields | 500 (L, H), 800 (LL, HH) |
| Equipment stopped (a status tag goes to stopped) | `AlarmConditionType` | 700 |
| Sensor failure (PV with bad quality) | `AlarmConditionType` | 300 |
| Warnings, e.g. "Strainer differential pressure trending high on 11-P101" | `BaseEventType` | 400 |
| Operator messages, e.g. "Shift handover completed in U11" | `BaseEventType` | 100 |

Limits are set around each tag's base value (H and L at 10 % of the range, HH and LL at 18 %) with a 1 % deadband. Alarms come from the data: process upsets push a random PV out of its band for 1 to 10 minutes, and normal drift, setpoint steps, equipment trips and sensor faults raise alarms as well. The alarm fields are `ActiveState/Id`, `AckedState/Id`, `Retain`, `Severity`, `Message`, `SourceName`, `ConditionName` and `LimitState/CurrentState`. Retained conditions are kept for `ConditionRefresh`.

Acknowledgement is simulated: an alarm is acknowledged by a made-up operator 5 s to 3 min after it goes active. The `Acknowledge` and `Confirm` methods are not implemented.

```
--no-alarms               disable alarms, warnings and messages
--upsets-per-hour N       upsets per 1000 alarmed tags (default 20)
--messages-per-hour N     warnings and messages per 1000 alarmed tags (default 15)
```

## Scaling and stress testing

`--trains N` duplicates every unit as parallel trains (`U11`, `U11B`, `U11C`, …):

| `--trains` | Tags | Equipment | Startup |
|---|---|---|---|
| 1 (default) | 1,057 | 140 | < 1 s |
| 10 | 10,570 | 1,400 | ~6 s |
| 100 | 105,700 | 14,000 | ~60 s, ~3.5 GB RAM |

Update rates:

* **fast** tags (most `_PV`, `_OP`, `_CV`) are written every `--fast-ms` (default 1000 ms)
* **slow** tags (tank levels and temperatures, emissions analyzers) every `--slow-s` (default 10 s)
* **lab** tags every `--lab-s` (default 3600 s; use e.g. `--lab-s 60` to test them quickly)
* `_SP` and status tags are written only when they change

Only changed values are written. Every 10 s the server logs its throughput: writes/s, tick time, load, overruns, active faults and client setpoint writes. This helps you tell whether the server or the client is the bottleneck. Measured on an Apple Silicon laptop:

* about 75k writes/s with no subscribers (100k tags at 1 s, about 50 % load)
* one client subscribed to all 10k tags at `--trains 10` (about 8k notifications/s) put the server at about 40 % load, so expect a ceiling of roughly 20k notifications/s per server process

To go beyond that, increase `--fast-ms`, use `--no-metadata`, or run several server instances on different ports.

For 100k to 1M tags, use the Rust runtime in [`rust/`](rust/README.md). It serves the same plant model, exported with `tools/export_plant.py`, and has the same address space, signals, alarms and events. It handles 1,057,000 tags (`--trains 1000`) and adds an in-memory history (default 10 min), so clients can read back what they missed while reconnecting. Its endpoint is `opc.tcp://127.0.0.1:4840/`, without the `/opcua/` path.

Export the full tag list (NodeId, tag, kind, data type, unit, range, rate, description) for your client configuration:

```bash
python opc-ua-server.py --trains 10 --export-tags tags.csv
```

## P&ID documentation

[`docs/pid/NVR-PID.pdf`](docs/pid/NVR-PID.pdf) is a set of P&IDs for one train of the plant (`--trains 1`), made for testing tools and AI agents that combine documents with live OPC UA data:

- a drawing list and a legend sheet
- one A3 P&ID per unit (21 sheets): equipment, process lines with line numbers, control valves with their fail action (FC/FO), off-page connectors and ISA 5.1 instrument bubbles
- on the [detailed units](#detailed-units-isolation-test-bed) (`NVR-PID-11-01`, `NVR-PID-13-01`) also manual block valves, check valves, vents and drains with their normal position (normally closed valves drawn filled, `LO`/`LC` marked), and a `ZI` position bubble under each control valve
- an instrument index with service, range, unit, normal value, LL/L/H/HH alarm limits, P&ID reference and OPC UA NodeId

The same content is in [`docs/pid/sheets/`](docs/pid/sheets/) as one SVG per drawing (tags are text, so they can be extracted) and in [`docs/pid/instrument-index.csv`](docs/pid/instrument-index.csv). As on real drawings, bubbles show the instrument letters and number only: `TI 012` on sheet `NVR-PID-11-01` is tag `11-TI012`.

Everything is generated from `plant.yaml`, so tags, ranges and alarm limits match the server (with the same `--config` and `--seed`). Regenerate after changing the plant:

```bash
python tools/pid_docs.py
```

The PDF is printed with a local Edge or Chrome; without one, use `--no-pdf` and print `NVR-PID.html` from a browser.

### DEXPI export

The unit P&IDs are also exported in both DEXPI formats, one file per drawing (`NVR-PID-11-01.xml` and so on). Both contain the same plant model, taken from the same layout as the PDF:

- equipment with tag name, DEXPI class (`CentrifugalPump`, `ProcessColumn`, `Tank`, ...) and nozzles
- one piping network system per process line, with line number, nominal diameter, fluid code, flow direction (single flow), control valves and connections from nozzle to nozzle
- control valves with their DEXPI valve class (`GlobeValve`, `ButterflyValve`, `AngleGlobeValve`) and an actuator with its fail action (`FailClose`/`FailOpen`, shown as FC/FO)
- on detailed units: manual valves (`GateValve`, `BallValve`, `SwingCheckValve`) with tag and normal position, `PipeTee`s with vent and drain branches ending in a `VentLine` or `Funnel`, vent and drain nozzles `N4`/`N5` on the drums, and `ZI` position transmitters located on their control valve
- off-page connectors that name the matching connector on the next drawing
- one process instrumentation function per instrument (ISA category, modifier, functions and number), with its sensing location, signal lines to its valve, and loop functions and actuating systems for control loops
- the OPC UA NodeId of every signal, plus range, engineering unit, normal value and LL/L/H/HH alarm limits

| | DEXPI 1.3 | DEXPI 2.0.1 |
|---|---|---|
| Folder | [`docs/pid/dexpi/`](docs/pid/dexpi/) | [`docs/pid/dexpi2/`](docs/pid/dexpi2/) |
| Format | Proteus XML, schema 4.2 (`PlantModel`) | DEXPI XML (`Model`, imports Core and Plant 2.0.1) |
| Graphics | positions and centre lines (mm, origin bottom left), no symbols | complete drawing: shape catalogue with the symbols, labels bound to the plant attributes, connector lines and drawing notes, without drawing frame or title block (mm, origin top left; `--frame` adds them) |
| OPC UA data | generic attribute set `OpcUaAttributes` (`NodeId_PV`, `RangeLow`, `AlarmLimitHH`, ...) | `PersistentIdentifiers` with context `OPC UA NodeId PV` (and the instrument tag with context `NVR instrument tag`); range, normal value and alarm limits as `Core/QualifiedValue` (scope Rated/Operating/Alarm, range LowerLimit/Normal/UpperLimit) in `/NvrInstrument.Values`, a `ClassExtension` declared in each file |

Regenerate with:

```bash
python tools/dexpi_export.py     # DEXPI 1.3
python tools/dexpi2_export.py    # DEXPI 2.0.1
```

The DEXPI 2.0.1 diagram is exported without the A3 drawing frame and the title block in the lower right corner, and its extent (`MinX`/`MinY`/`MaxX`/`MaxY`) is fitted to the content, so it reads as a process diagram on screen rather than a printed sheet. The title block data (drawing number, revision, sheet, date) is still in `MetaData`. Add `--frame` to export the full sheet with frame and title block, as in the PDF.

#### DEXPI 2.0.1 file layout

Each file in `docs/pid/dexpi2/` holds one drawing (one unit) and is self-contained:

```
Model  name="NVR_PID_11_01"  uri="urn:nvr:pid:NVR-PID-11-01"
├─ Import  Core, Plant                       https://data.dexpi.org/models/2.0.1/…
├─ ClassExtension NvrInstrument              extra properties on ProcessInstrumentationFunction
├─ ClassExtension NvrValve                   NormalPosition on OperatedValve (manual valves)
└─ Object Core/EngineeringModel
   ├─ ConceptualModel → Plant/PlantModel     the plant data
   │  ├─ PlantStructureItems                 ProcessPlant Plant_NVR, PlantArea Area_A10, PlantSection Section_U11
   │  ├─ MetaData, Notes                     title block (drawing number, revision, date) and drawing notes
   │  ├─ TaggedPlantItems                    equipment EQ_11_P101 …, each with
   │  │    └─ Nozzles                        ProcessNozzle N1/N2/N3 (process lines), N4/N5 (vent, drain; detailed
   │  │                                      units) and one InstrumentNozzle per sensor
   │  ├─ PipingNetworkSystems                one per process line (PNS_U11_k) → Segment S1 →
   │  │    ├─ Items                          control valves (GlobeValve, ButterflyValve, AngleGlobeValve; Operation
   │  │    │                                 ContinuousOperation), manual valves (GateValve, BallValve,
   │  │    │                                 SwingCheckValve), PipeTee, Flow In/Out PipeOffPageConnector,
   │  │    │                                 VentLine/Funnel at the open end of a vent or drain line
   │  │    └─ Connections                    Pipe, from nozzle/valve node to the next
   │  │  └─ more Segments S2 …               a vent or drain branch, from the tee's third node via its valve
   │  │                                      to a VentLine or Funnel
   │  ├─ ProcessInstrumentationFunctions     one per instrument (PIF_11_TI061 …), with
   │  │    ├─ ProcessSignalGeneratingFunctions + MeasuringLineFunction   sensor on its instrument nozzle
   │  │    │                                 (a ZI position sensor on its control valve instead)
   │  │    └─ ActuatingFunction + SignalConveyingFunction                for control loops
   │  ├─ ActuatingSystems                    ControlledActuator V_…_ACT (FailAction, FailActionRepresentation FC/FO)
   │  │                                      → OperatedValveReference to the valve
   │  └─ InstrumentationLoopFunctions        one per control loop
   ├─ Diagram → Core/Diagram.Diagram         the drawing (mm, origin top left, y down; extent fitted to content)
   │  └─ Groups                              Label (drawing notes), Border (only with --frame), one RepresentationGroup per
   │                                         plant object (References Represents="#EQ_11_P101"), holding the
   │                                         symbol (ShapeUsage), tag labels and pipe ConnectorLines
   └─ ShapeCatalogues                        the symbols (pumps, vessels, instrument bubbles, valves, arrows)
```

**IDs** are stable and readable, so they can be used to look things up across files and runs:

| Prefix | Object | Example |
|---|---|---|
| `EQ_` | equipment | `EQ_11_P101` (tag `11-P101`) |
| `NZ_` | nozzle | `NZ_11_P101_N1`, `NZ_11_E101_I_061_TI` |
| `PIF_` | instrument and its sub-functions | `PIF_11_TI061` (tag `11-TI061`) |
| `V_` | control valve, actuating system; manual valve | `V_11_TV011`; `V_11_HV001` (tag `11-HV001`) |
| `TEE_`, `END_` | branch tee, vent or drain end (named after its valve) | `TEE_11_HV005`, `END_11_HV005` |
| `LOOP_` | control loop | `LOOP_11_TIC011` |
| `PNS_` | process line, segment, pipe | `PNS_U11_2`, `PNS_U11_2_S1_P_1` |
| `OPC_` | off-page connector | `OPC_NVR_PID_12_01_IN` |

**OPC UA links.** Equipment carries a `PersistentIdentifier` with context `OPC UA NodeId` (for example `ns=2;s=NVR.A10.U11.11-P101`). Each instrument carries its tag (context `NVR instrument tag`) and one NodeId per signal, with context `OPC UA NodeId PV`, `SP`, `OP`, `CV` or `LV`. Extra instrument data uses the `NvrInstrument` extension: `/NvrInstrument.Service`, `.EngineeringUnit` and `.UpdateRate` as text, and `/NvrInstrument.Values` as a list of `Core/QualifiedValue` (range low/high, normal value, LL/L/H/HH alarm limits, each with a `DisplayText` such as `HH 321.9 degC`).

**Between drawings.** A line leaving a sheet ends in a `FlowOutPipeOffPageConnector` numbered `<drawing>-OUT`; the next sheet starts with a `FlowInPipeOffPageConnector` numbered `<drawing>-IN`. Both hold a `PipeOffPageConnectorReferenceByNumber` that names the other drawing and connector. Connectors at the battery limit have no reference.

**Valves and flow.** The valve class and fail action of each control valve come from `simulator/plant.yaml` (`valve:` and `fail:` on the loop tags, for example `valve: ButterflyValve, fail: FO` on the drum pressure loop). Every `PipingNetworkSegment` has `FlowDirection` `SingleFlowPipingNetworkSegment`, and its pipes run from source to target in the direction of flow. The fail action is drawn next to the actuator with a `FailActionLabel` bound to `FailActionRepresentation`. The DEXPI 1.3 files carry the same data as the `ComponentClass` of the valve and as the generic attributes `FailActionSpecialization`, `FailActionRepresentationAssignmentClass` and `FlowDirectionSpecialization`.

**Manual valves and isolation.** Every valve has a `PersistentIdentifier` with context `NVR valve tag` with its full tag (control valves `11-FV026`, manual valves `11-HV001`). On detailed units every manual valve has its tag as `PipingComponentNumber`, and its normal position in `/NvrValve.NormalPosition` (`NormallyOpen`, `NormallyClosed`, `LockedOpen`, `LockedClosed`); a control valve with a `ZI` carries the position NodeId with context `OPC UA NodeId position`. Following the pipes' source and target nodes through the valves and tees gives the isolation boundaries, and the `ZI` values give the live position of the control valves on them. In the DEXPI 1.3 files the same data is in the generic attributes `NormalPosition`, `PositionTag` and `PositionNodeId` (set `NvrAttributes`), and the branch segments connect from connection point 3 of the `PipeTee`.

#### Validation

`tools/dexpi_validate.py` checks the exports against the official schemas: DEXPI 1.3 files against the Proteus 4.2 XSD, and DEXPI 2.0 files against the DEXPI 2.0.1 XSD plus the DEXPI 2.0.1 class model. The class model check covers what the XSD cannot: known concrete classes, properties that exist on the class, composition/reference/data used as declared, value and reference types, multiplicities, ids and enumeration literals. The schemas are not stored in this repository; `fetch_schemas.py` downloads pinned versions and checks their SHA-256 hashes:

```bash
pip install -r requirements-dev.txt
python tools/dexpi_schemas/fetch_schemas.py
python tools/dexpi_validate.py --selftest   # the official DEXPI 2.0.1 example P&ID must pass
python tools/dexpi_validate.py              # all exports
```

The class model ([`tools/dexpi_schemas/dexpi-2.0.1/classes.json`](tools/dexpi_schemas/dexpi-2.0.1/classes.json)) is derived from the model sources of the [DEXPI Specification 2.0.1](https://gitlab.com/dexpi/Specification) by `build_dexpi2_classes.py`, which reads them with `ast` without running them. Literals of enumerations that the specification defines in spreadsheets (units of measure, most `Plant/Enumerations`) are not in those sources, so the validator lists them instead of checking them. The exports use literals that appear in the official example P&ID (`FailClose`, `FailOpen`, `CentralLocation`, `PrimaryPipingNetworkSegment`) or, where the example has none, the names published in [OPC 30250 (OPC UA for DEXPI)](https://reference.opcfoundation.org/specs/OPC-30250/9.23) (`SingleFlowPipingNetworkSegment`, `ContinuousOperation`).

### Interlock matrices

```bash
python tools/interlock_export.py    # writes docs/interlocks
```

For each detailed unit the export writes an interlock (cause & effect) matrix and two synthetic control-system reports that implement it, with known differences, as test data for importing and validating interlocks:

| File | What it is |
|---|---|
| `NVR-IM-<unit>.json` | The matrix (`varde-ic-matrix/1`): functions (shutdown level, SIL, SIF, implementing system), causes (tag, condition, limit, delay, voting, inhibit), effects (tag, action, safe state, reset, override) and links |
| `NVR-IM-<unit>.csv` | The same matrix as a cause & effect grid, as a spreadsheet holds it (`varde-ic-matrix-csv/1`): effect rows on top, causes as rows, `X` (or `X+5s`) in a cell |
| `NVR-REF-<unit>.csv` | An Experion-style cross-module reference report: each cause's alarm flag, through a logic module (`11IF003L`), to the effect's interlock pin (`DEVCTLA.SI` on a pump, `PIDA.SI` on a control valve's loop; `II` for a process interlock). A link of the separate safety system shows only as the trip status from the safety controller over `ECI` |
| `NVR-PNT-<unit>.csv` | An Experion-style point report: every DCS point with description, range, unit and alarm trip points (`PVHHALM.TP` … `PVLLALM.TP`), the logic modules, and their text comments (in Norwegian) |
| `NVR-IM-<unit>-planted.json` | The differences between the matrix and the reports, which a validation must find, and nothing else: a link not wired, a link not in the matrix, a different limit, a safety interlock wired as a process interlock, and a cause on a tag on no P&ID |
| `NVR-SD-levels.json` | The shutdown levels and which trips which (`varde-shutdown-levels/1`) |

The interlocks come from the `interlocks:` sections of the templates in `simulator/plant.yaml` (see the comment at its top), the limits from the server's alarm limits, and the targets ("next pump", a loop's control valve) from the P&ID layout, so the matrix, the drawings and the live tags agree. The reports only look like an Experion export: page header rows before the column header, quoted fields, negative numbers as `="-2.5"`, `NAN` for a limit not configured and `NA` for not applicable, a byte order mark, CRLF line ends and UTF-8 text; block and pin names are invented. The reference report lists each connection from both ends. Delays and voting inside a logic module are not in either report.

## Options

```
--endpoint URL        server endpoint (default opc.tcp://127.0.0.1:4840/opcua/)
--config YAML         plant definition (default simulator/plant.yaml)
--trains N            parallel trains per unit (default 1, ~1k tags)
--fast-ms MS          fast tag update period (default 1000)
--slow-s S            slow tag update period (default 10)
--lab-s S             lab sample interval (default 3600)
--faults SHARE        share of sensor/lab tags in a fault (default 0.01, 0 disables)
--fault-duration S    mean fault duration (default 600)
--no-alarms           disable alarms, warnings and messages (events)
--upsets-per-hour N   process upsets per 1000 alarmed tags (default 20)
--messages-per-hour N warnings and messages per 1000 alarmed tags (default 15)
--seed N              random seed (default 42)
--export-tags CSV     write the tag list to a CSV file
--no-metadata         skip EURange/EngineeringUnits properties
--stats-s S           throughput log interval (default 10)
--log-level LEVEL     logging level (default INFO)
```

## Testing

Any OPC UA client works, for example [UaExpert](https://www.unified-automation.com/products/development-tools/uaexpert.html) or the [FreeOpcUa client GUI](https://github.com/FreeOpcUa/opcua-client-gui). To see alarms, subscribe to events on the `Server` object, see [Alarms and events](#alarms-and-events).

## License

This project is licensed under the LGPL-3.0 License, see [LICENSE.md](LICENSE.md). It is based on the original OPC UA simulation server by Flo Pachinger (Cisco Systems), which is itself based on the [FreeOpcUa](https://github.com/FreeOpcUa) server examples.
