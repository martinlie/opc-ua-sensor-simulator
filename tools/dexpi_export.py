"""Exports the Nordvik Refinery P&IDs (one train) as DEXPI 1.3 files (Proteus XML, schema 4.2).

One PlantModel file per unit drawing, written to docs/pid/dexpi/NVR-PID-<unit>-01.xml. The content and the
positions come from the same layout as tools/pid_docs.py, so the XML matches the SVG/PDF drawings:

  Equipment                       with tag name, position and nozzles (inlet N1, outlet N2, fuel gas N3)
  PipingNetworkSystem/Segment     process lines with line number, nominal diameter, fluid code, centre lines,
                                  control valves (GlobeValve, ButterflyValve, ... from plant.yaml) and off-page connectors to the next drawing;
                                  on detailed units also manual block and check valves (NvrAttributes NormalPosition),
                                  tees with vent and drain branches, and vent/drain nozzles N4/N5
  ProcessInstrumentationFunction  one per instrument (ISA letters + number), with the sensing equipment,
                                  signal lines to the valves and an OpcUaAttributes set: NodeId per signal,
                                  range, engineering unit, normal value and alarm limits
  InstrumentationLoopFunction     one per control loop
  ActuatingSystem                 one per control valve

Coordinates are millimetres on the A3 sheet with the origin bottom left (Proteus convention, y up).
No shape catalogue is included: viewers show positions and lines, not the symbols.
"""

import argparse
import math
import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import pid_docs as P  # noqa: E402
from simulator.alarms import limit_levels  # noqa: E402
from simulator.plant import DEFAULT_CONFIG, load_plant  # noqa: E402

RDL = "http://sandbox.dexpi.org/rdl/"
EQUIPMENT_CLASS = {"pump": "CentrifugalPump", "column": "ProcessColumn", "drum": "Vessel",
                   "exchanger": "TubularHeatExchanger", "furnace": "Furnace", "reactor": "PressureVessel",
                   "compressor": "CentrifugalCompressor", "tank": "Tank", "stream": "CustomEquipment",
                   "analyzer": "CustomEquipment", "generator": "CustomEquipment"}
CUSTOM_TYPE = {"stream": "Product sample point", "analyzer": "Stack with emissions analyzer",
               "generator": "Gas turbine generator"}
SIGNAL_SUFFIX = ("PV", "SP", "OP", "CV", "LV")


POSITION_TEXT = {"NO": "NormallyOpen", "NC": "NormallyClosed", "LO": "LockedOpen", "LC": "LockedClosed"}
VALVE_NAME = {"block": "block valve", "check": "check valve", "vent": "vent valve", "drain": "drain valve"}

def nid(s):
    """XML IDs must not start with a digit; tags such as 11-P101 get a prefix."""
    return s.replace(" ", "_").replace('"', "in")


class Doc:
    def __init__(self, height):
        self.h = height
        self.ids = set()

    def el(self, parent, tag, **attrs):
        e = ET.SubElement(parent, tag) if parent is not None else ET.Element(tag)
        for k, v in attrs.items():
            if v is not None:
                e.set(k, str(v))
        if "ID" in attrs:
            assert attrs["ID"] not in self.ids, attrs["ID"]
            self.ids.add(attrs["ID"])
        return e

    def item(self, parent, tag, id_, cls, name=None):
        return self.el(parent, tag, ID=id_, ComponentClass=cls, ComponentClassURI=RDL + cls, ComponentName=name)

    def xy(self, x, y):
        return {"X": f"{x:.2f}", "Y": f"{self.h - y:.2f}"}

    def position(self, parent, x, y):
        p = self.el(parent, "Position")
        self.el(p, "Location", **self.xy(x, y), Z="0")
        self.el(p, "Axis", X="0", Y="0", Z="1")
        self.el(p, "Reference", X="1", Y="0", Z="0")

    def presentation(self, parent, weight="0.35"):
        self.el(parent, "Presentation", Layer="Default", Color="Black", LineType="Solid", LineWeight=weight,
                R="0", G="0", B="0")

    def centerline(self, parent, pts, weight="0.5"):
        c = self.el(parent, "CenterLine", NumPoints=len(pts))
        self.presentation(c, weight)
        for x, y in pts:
            self.el(c, "Coordinate", **self.xy(x, y), Z="0")

    def connection_points(self, parent, ref, *nodes):
        """Proteus: the first Node is the reference point, the next ones are numbered connection points."""
        cp = self.el(parent, "ConnectionPoints", NumPoints=1 + len(nodes), FlowIn="1",
                     FlowOut="2" if len(nodes) > 1 else None)
        for k, (x, y) in enumerate((ref, *nodes)):
            n = self.el(cp, "Node", ID=f"{parent.get('ID')}-node{k}", Type="process")
            self.position(n, x, y)

    def attrs(self, parent, set_name, items):
        items = [i for i in items if i[2] not in (None, "")]
        if not items:
            return
        g = self.el(parent, "GenericAttributes", Number=len(items), Set=set_name)
        for name, fmt, value, *units in items:
            self.el(g, "GenericAttribute", Name=name, Format=fmt, Value=value,
                    Units=units[0] if units and units[0] else None,
                    AttributeURI=RDL + name if set_name == "DexpiAttributes" else None)


def num(v):
    return P.fmt(v) or None


def instrument_attrs(ins, area, unit):
    pv = ins.pv
    cat, mod, funcs = P.isa_parts(ins.letters)
    dexpi = [("ProcessInstrumentationFunctionCategoryAssignmentClass", "string", cat),
             ("ProcessInstrumentationFunctionModifierAssignmentClass", "string", mod),
             ("ProcessInstrumentationFunctionsAssignmentClass", "string", funcs),
             ("ProcessInstrumentationFunctionNumberAssignmentClass", "string", ins.number),
             ("LocationAssignmentClass", "string", "Field" if ins.kind == "lv" else "CentralControlRoom")]
    lim = {}
    if ins.kind in ("pv", "loop") and not pv.params.get("tracks"):
        lim = {k: float(v[0]) for k, v in limit_levels([pv.base], [pv.lo], [pv.hi]).items()}
    opc = [("Tag", "string", ins.stem), ("Service", "string", pv.desc), ("Type", "string", P.KIND_TEXT[ins.kind]),
           ("Signals", "string", ins.signals), ("Area", "string", f"{area.id} {area.name}"),
           ("Unit", "string", f"{unit.id} {unit.name}"), ("DataType", "string", pv.vtype),
           ("EngineeringUnit", "string", pv.eu)]
    for t in ins.tags:
        opc.append((f"NodeId_{t.name.rsplit('_', 1)[1]}", "string", f"ns={P.NS};s={t.path}"))
    if pv.vtype != "Boolean":
        opc += [("RangeLow", "double", num(pv.lo), pv.eu), ("RangeHigh", "double", num(pv.hi), pv.eu)]
        if ins.kind not in ("cv", "status"):
            opc.append(("NormalValue", "double", num(pv.base), pv.eu))
        for key, name in ((-2, "AlarmLimitLL"), (-1, "AlarmLimitL"), (1, "AlarmLimitH"), (2, "AlarmLimitHH")):
            if key in lim:
                opc.append((name, "double", num(lim[key]), pv.eu))
    opc.append(("UpdateRate", "string", pv.rate))
    return dexpi, opc


def unit_model(doc, root, area, unit, model, dwg, link_ids):
    eq_ids = {}
    for rec in model["equipment"]:
        eq = rec["eq"]
        cls = EQUIPMENT_CLASS[eq.template]
        e = doc.item(root, "Equipment", "EQ-" + eq.id, cls, eq.template)
        doc.presentation(e)
        x0, y0, x1, y1 = rec["bbox"]
        ext = doc.el(e, "Extent")
        doc.el(ext, "Min", **doc.xy(x0, y1), Z="0")
        doc.el(ext, "Max", **doc.xy(x1, y0), Z="0")
        doc.position(e, rec["x"], rec["y"])
        doc.attrs(e, "DexpiAttributes", [("TagNameAssignmentClass", "string", eq.id),
                                         ("TypeAssignmentClass", "string", CUSTOM_TYPE.get(eq.template))])
        doc.attrs(e, "OpcUaAttributes", [("Name", "string", eq.name), ("Area", "string", f"{area.id} {area.name}"),
                                         ("Unit", "string", f"{unit.id} {unit.name}"),
                                         ("NodeId", "string", f"ns={P.NS};s={eq.path}")])
        for n, (key, label) in enumerate((("inlet", "INLET"), ("outlet", "OUTLET")), 1):
            if rec[key]:
                nz = doc.item(e, "Nozzle", f"EQ-{eq.id}-N{n}", "Nozzle", label)
                doc.position(nz, *rec[key])
                doc.attrs(nz, "DexpiAttributes", [("SubTagNameAssignmentClass", "string", f"N{n}")])
                doc.connection_points(nz, rec[key], rec[key])
        for n, at in rec["extra_nozzles"]:
            # vent (N4) and drain (N5) nozzles on detailed units
            nz = doc.item(e, "Nozzle", f"EQ-{eq.id}-{n}", "Nozzle", "VENT" if n == "N4" else "DRAIN")
            doc.position(nz, *at)
            doc.attrs(nz, "DexpiAttributes", [("SubTagNameAssignmentClass", "string", n)])
            doc.connection_points(nz, at, at)
        eq_ids[id(eq)] = e

    # fuel gas inlet on fired heaters
    for ln in model["lines"]:
        if ln["fluid"] == "FG":
            e = eq_ids[id(ln["to"])]
            nz = doc.item(e, "Nozzle", f"EQ-{ln['to'].id}-N3", "Nozzle", "FUEL GAS INLET")
            doc.position(nz, *ln["pts"][-1])
            doc.attrs(nz, "DexpiAttributes", [("SubTagNameAssignmentClass", "string", "N3")])
            doc.connection_points(nz, ln["pts"][-1], ln["pts"][-1])

    valve_ids = {}

    def ends(v):
        rot, h = math.radians(v.get("rot", 0.0)), v["h"]
        return ((v["x"] - h * math.cos(rot), v["y"] - h * math.sin(rot)),
                (v["x"] + h * math.cos(rot), v["y"] + h * math.sin(rot)))

    def add_valve(seg, v):
        """A control, manual or check valve; returns its id."""
        a, b = ends(v)
        if v["kind"] == "control":
            vid = "V-" + nid(f"{unit.id[1:]}-{v['label']}")
            name, number, extra = "control valve", f"{unit.id[1:]}-{v['label'].replace(' ', '')}", []
            if v.get("position_ins"):
                extra = [("PositionTag", "string", v["position_ins"].stem),
                         ("PositionNodeId", "string", f"ns={P.NS};s={v['position_ins'].pv.path}")]
        else:
            vid = "V-" + nid(v["tag"])
            name, number = VALVE_NAME[v["kind"]], v["tag"]
            extra = [("NormalPosition", "string", POSITION_TEXT.get(v["position"]))]
        pc = doc.item(seg, "PipingComponent", vid, v["cls"], name)
        doc.position(pc, v["x"], v["y"])
        doc.attrs(pc, "DexpiAttributes", [("PipingComponentNameAssignmentClass", "string", number)])
        doc.attrs(pc, "NvrAttributes", extra)
        doc.connection_points(pc, (v["x"], v["y"]), a, b)
        valve_ids[id(v)] = vid
        return vid

    def add_end(seg, end, tag):
        eid = "END-" + nid(tag)
        pc = doc.item(seg, "PipingComponent", eid, end["kind"], "drain funnel" if end["kind"] == "Funnel" else "vent")
        doc.position(pc, end["x"], end["y"])
        doc.connection_points(pc, (end["x"], end["y"]), (end["x"], end["y"]))
        return eid

    for k, ln in enumerate(model["lines"], 1):
        label = ln["label"]
        sys_id = f"PNS-{unit.id}-{k:02d}"
        pns = doc.item(root, "PipingNetworkSystem", sys_id, "PipingNetworkSystem")
        size, fluid = ln.get("size"), ln["fluid"]
        if label:
            size, fluid = label.split("-")[0], label.split("-")[1]
        dexpi = [("LineNumberAssignmentClass", "string", label),
                 ("NominalDiameterRepresentationAssignmentClass", "string", size),
                 ("FluidCodeAssignmentClass", "string", fluid)]
        doc.attrs(pns, "DexpiAttributes", dexpi)
        seg = doc.item(pns, "PipingNetworkSegment", sys_id + "-S1", "PipingNetworkSegment")
        doc.attrs(seg, "DexpiAttributes", dexpi + [("FlowDirectionSpecialization", "string",
                                                     "SingleFlowPipingNetworkSegment")])

        pts = list(ln["pts"])
        from_id = from_node = to_id = None
        if ln["from"] is not None:
            nozzle = ln.get("from_nozzle", "N2")
            from_id, from_node = f"EQ-{ln['from'].id}-{nozzle}", "1"
        if ln["to"] is not None:
            to_id = f"EQ-{ln['to'].id}-N3" if ln["fluid"] == "FG" else f"EQ-{ln['to'].id}-N1"
        op = ln["offpage"]
        if op and op["side"] == "in":
            from_id, from_node = offpage(doc, seg, unit, dwg, op, pts[0], link_ids), "1"
        # centre lines are split at the valves and tees
        s0, branches = 0.0, []
        for it in ln["valves"]:
            if it["kind"] == "tee":
                s_in = s_out = P.along(pts, (it["x"], it["y"]))
            else:
                s_in, s_out = (P.along(pts, q) for q in ends(it))
            doc.centerline(seg, P.cut(pts, s0, s_in))
            s0 = s_out
            if it["kind"] == "tee":
                tid = "TEE-" + nid(it["branch"]["valve"]["tag"])
                pc = doc.item(seg, "PipingComponent", tid, "PipeTee", "branch tee")
                doc.position(pc, it["x"], it["y"])
                doc.connection_points(pc, (it["x"], it["y"]), *[(it["x"], it["y"])] * 3)
                branches.append((it, tid))
            else:
                add_valve(seg, it)
        doc.centerline(seg, P.cut(pts, s0, P.length(pts)))
        if ln.get("end"):
            to_id = add_end(seg, ln["end"], ln["valves"][-1]["tag"])
        if op and op["side"] == "out":
            to_id = offpage(doc, seg, unit, dwg, op, pts[-1], link_ids)
        doc.el(seg, "Connection", FromID=from_id, FromNode=from_node if from_id else None,
               ToID=to_id, ToNode="1" if to_id else None)

        # vent and drain branches: one more segment each, from the tee's third connection point
        for n, (t, tid) in enumerate(branches, 2):
            br = t["branch"]
            bseg = doc.item(pns, "PipingNetworkSegment", f"{sys_id}-S{n}", "PipingNetworkSegment")
            doc.attrs(bseg, "DexpiAttributes", [("NominalDiameterRepresentationAssignmentClass", "string",
                                                 br["size"]), ("FluidCodeAssignmentClass", "string", fluid),
                                                ("FlowDirectionSpecialization", "string",
                                                 "SingleFlowPipingNetworkSegment")])
            bp = br["pts"]
            s_in, s_out = (P.along(bp, q) for q in ends(br["valve"]))
            doc.centerline(bseg, P.cut(bp, 0.0, s_in))
            add_valve(bseg, br["valve"])
            doc.centerline(bseg, P.cut(bp, s_out, P.length(bp)))
            end_id = add_end(bseg, br["end"], br["valve"]["tag"])
            doc.el(bseg, "Connection", FromID=tid, FromNode="3", ToID=end_id, ToNode="1")

    for rec in model["instruments"]:
        ins, eq = rec["ins"], rec["eq"]
        pid = "PIF-" + ins.stem
        f = doc.item(root, "ProcessInstrumentationFunction", pid, "ProcessInstrumentationFunction",
                     f"{ins.kind} instrument")
        doc.position(f, rec["x"], rec["y"])
        dexpi, opc = instrument_attrs(ins, area, unit)
        doc.attrs(f, "DexpiAttributes", dexpi)
        doc.attrs(f, "OpcUaAttributes", opc)
        if ins.kind in ("pv", "loop", "status"):
            s = doc.item(f, "ProcessSignalGeneratingFunction", pid + "-PSGF", "ProcessSignalGeneratingFunction")
            # a valve position transmitter is located on its control valve
            located = valve_ids[id(rec["valve"])] if rec.get("valve") else "EQ-" + eq.id
            doc.el(s, "Association", Type="is located in", ItemID=located)
            m = doc.item(f, "InformationFlow", pid + "-ML", "MeasuringLineFunction")
            doc.el(m, "Association", Type="has logical start", ItemID=pid + "-PSGF")
            doc.el(m, "Association", Type="has logical end", ItemID=pid)
        valves = [v for v in model["valves"] if v["ins"] is ins]
        for v in valves:
            vid = valve_ids[id(v)]
            a = doc.item(f, "ActuatingFunction", pid + "-AF", "ActuatingFunction")
            doc.el(a, "Association", Type="is fulfilled by", ItemID=vid + "-AS")
            s = doc.item(f, "InformationFlow", pid + "-SL", "SignalLineFunction")
            # Proteus: inherited PlantItem content (Association) comes before the subtype's own (CenterLine)
            doc.el(s, "Association", Type="has logical start", ItemID=pid)
            doc.el(s, "Association", Type="has logical end", ItemID=pid + "-AF")
            doc.centerline(s, [(rec["x"], rec["y"]), (v["x"], v["y"] - 6.5)], weight="0.2")
        if ins.kind == "loop":
            lf = doc.item(root, "InstrumentationLoopFunction", "LOOP-" + ins.stem, "InstrumentationLoopFunction")
            doc.attrs(lf, "DexpiAttributes", [("InstrumentationLoopFunctionNumberAssignmentClass", "string",
                                               ins.stem)])
            doc.el(lf, "Association", Type="is a collection including", ItemID=pid)

    for v in model["valves"]:
        vid = valve_ids[id(v)]
        a = doc.item(root, "ActuatingSystem", vid + "-AS", "ActuatingSystem")
        doc.el(a, "Association", Type="is a collection including", ItemID=vid)
        doc.el(a, "Association", Type="fulfills", ItemID=f"PIF-{v['ins'].stem}-AF")
        c = doc.item(a, "ActuatingSystemComponent", vid + "-ACT", "ControlledActuator")
        doc.position(c, v["x"], v["y"] - 4)
        if v["fail"]:
            fa = P.DEXPI_FAIL_ACTION[v["fail"]]
            doc.attrs(c, "DexpiAttributes", [("FailActionSpecialization", "string", fa),
                                             ("FailActionRepresentationAssignmentClass", "string", v["fail"])])


def offpage(doc, seg, unit, dwg, op, at, link_ids):
    side = op["side"].upper()
    cid = f"OPC-{dwg}-{side}"
    c = doc.item(seg, "PipeOffPageConnector", cid, "PipeOffPageConnector", op["text"].replace("\n", " "))
    # IDs are only unique per file; the persistent ID is what the other drawing refers to
    doc.el(c, "PersistentID", Identifier=cid, Context="NVR")
    doc.position(c, *at)
    doc.connection_points(c, at, at)
    target = op["drawing"]
    doc.attrs(c, "NvrAttributes", [("TargetDrawing", "string", target or "BATTERY LIMIT")])
    if target:
        other = f"OPC-{target}-{'IN' if side == 'OUT' else 'OUT'}"
        r = doc.item(c, "PipeOffPageConnectorReference", cid + "-REF", "PipeOffPageConnectorObjectReference")
        doc.el(r, "Association", Type="refers to", PersistentIDIdentifier=other, PersistentIDContext="NVR")
        link_ids.append((cid, other))
    return cid


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--seed", type=int, default=42, help="must match the server's --seed")
    ap.add_argument("--out", default=str(ROOT / "docs" / "pid" / "dexpi"))
    ap.add_argument("--date", default=datetime.now().date().isoformat(), help="issue date")
    args = ap.parse_args()

    plant = load_plant(args.config, trains=1, seed=args.seed)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    units = [(a, u) for a in plant.areas for u in a.units]
    dwg_of_unit = {u.path: f"NVR-PID-{u.id[1:]}-01" for _, u in units}
    sheets = 2 + len(units) + 1
    all_ids, links = set(), []
    for k, (area, unit) in enumerate(units):
        prev_u, next_u = P.neighbours(area, unit)
        dwg = dwg_of_unit[unit.path]
        _, _, model = P.unit_sheet(plant, area, unit, unit.id[1:], dwg, dwg_of_unit, prev_u, next_u, 3 + k,
                                   sheets, args.date)
        doc = Doc(P.H)
        root = doc.el(None, "PlantModel")
        root.set("xmlns:xsi", "http://www.w3.org/2001/XMLSchema-instance")
        root.set("xsi:noNamespaceSchemaLocation", "ProteusPIDSchema_4.2.xsd")
        doc.el(root, "PlantInformation", SchemaVersion="4.2", OriginatingSystem="opc-ua-sensor-simulator",
               Date=args.date, Time="00:00:00", Is3D="no", Units="Millimetre", Discipline="PID")
        root[0].append(ET.Element("UnitsOfMeasure", Distance="Millimetre"))
        ext = doc.el(root, "Extent")
        doc.el(ext, "Min", X="0", Y="0", Z="0")
        doc.el(ext, "Max", X=str(P.W), Y=str(P.H), Z="0")
        d = doc.el(root, "Drawing", Name=dwg, Type="PID")
        doc.presentation(d)
        dext = doc.el(d, "Extent")
        doc.el(dext, "Min", X="0", Y="0", Z="0")
        doc.el(dext, "Max", X=str(P.W), Y=str(P.H), Z="0")
        doc.attrs(d, "DexpiAttributes", [
            ("DrawingNumberAssignmentClass", "string", dwg),
            ("DrawingNameAssignmentClass", "string",
             f"{area.id} {area.name.upper()} - {unit.id} {unit.name.upper()}"),
            ("RevisionNumberAssignmentClass", "string", P.REV),
            ("DrawingSubTitleAssignmentClass", "string", "PIPING & INSTRUMENTATION DIAGRAM")])
        doc.attrs(d, "OpcUaAttributes", [("Plant", "string", "Nordvik Refinery (NVR), fictional, for testing"),
                                         ("Area", "string", f"{area.id} {area.name}"),
                                         ("Unit", "string", f"{unit.id} {unit.name}"),
                                         ("NodeId", "string", f"ns={P.NS};s={unit.path}")])
        unit_model(doc, root, area, unit, model, dwg, links)

        # every reference must resolve inside the file
        for e in root.iter():
            for a in ("FromID", "ToID", "ItemID"):
                if e.get(a):
                    assert e.get(a) in doc.ids, f"{dwg}: dangling {a}={e.get(a)}"
        all_ids |= doc.ids
        ET.indent(root, space=" ")
        path = out / f"{dwg}.xml"
        ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)
        ET.parse(path)
        n_ins = len(model["instruments"])
        print(f"{path.name}: {len(model['equipment'])} equipment, {len(model['lines'])} lines, "
              f"{len(model['valves'])} valves, {n_ins} instruments")
    for src, dst in links:
        assert dst in all_ids, f"off-page connector {src} points at missing {dst}"
    print(f"Wrote {len(units)} DEXPI files to {out}")


if __name__ == "__main__":
    main()
