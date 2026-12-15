"""Exports the Nordvik Refinery P&IDs (one train) as DEXPI 2.0.1 files (DEXPI XML).

One file per unit drawing, written to docs/pid/dexpi2/NVR-PID-<unit>-01.xml. The content and the geometry come
from the same layout as tools/pid_docs.py, so a DEXPI 2.0 viewer draws the same sheet as the PDF.

Plant model (Plant/PlantModel):
  PlantStructureItems             ProcessPlant NVR > PlantArea (A10 ...) > PlantSection (U11 ...)
  TaggedPlantItems                equipment with tag name, description, process nozzles N1 (inlet), N2 (outlet),
                                  N3 (fuel gas) and one instrument nozzle per sensor
  PipingNetworkSystems            one per process line: line number, size, fluid code; a segment with pipes from
                                  nozzle to nozzle (FlowDirection single flow), control valves (class from
                                  plant.yaml: GlobeValve, ButterflyValve, AngleGlobeValve, ...) and off-page
                                  connectors that name the connector and drawing at the other end
  ProcessInstrumentationFunctions one per instrument: ISA category/modifier/functions and number, sensing function
                                  at an instrument nozzle, actuating function and signal lines for control loops
  InstrumentationLoopFunctions, ActuatingSystems (ControlledActuator with FailAction from plant.yaml)
  MetaData, Notes                 title block and drawing notes

OPC UA data, using standard DEXPI constructs where they exist:
  PersistentIdentifiers           Context "OPC UA NodeId <signal>" (PV, SP, OP, CV, LV), Value ns=2;s=...; the
                                  instrument tag (e.g. 11-FIC026) with Context "NVR instrument tag"; valves (control and
                                  manual) carry their tag (e.g. 11-FV026, 11-HV012) with Context "NVR valve tag"
  /NvrInstrument.Values           Core/QualifiedValue objects: instrument range (Scope Rated, LowerLimit/
                                  UpperLimit), normal value (Operating, Normal), alarm limits (Alarm, LL/L/H/HH)
  /NvrInstrument.Service, .EngineeringUnit, .UpdateRate
                                  declared in the file as a ClassExtension of ProcessInstrumentationFunction

Diagram (Core/Diagram.Diagram): a shape catalogue with the drawing's symbols, one representation group per plant
object with shape usages, labels (text templates bound to the plant attributes), connector lines between piping
node positions, and the drawing notes as a label. Coordinates are mm on the A3 sheet, origin top left, y down
(the DEXPI 2.0 convention).

By default the diagram has no drawing frame or title block (the title block data is still in MetaData), and its
extent is fitted to the content, so the files read as a process diagram on screen rather than a printed sheet.
--frame adds the frame and title block as the diagram border and uses the full A3 sheet as the extent.
"""

import argparse
import math
import re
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

CORE, PLANT = "https://data.dexpi.org/models/2.0.1/Core.xml", "https://data.dexpi.org/models/2.0.1/Plant.xml"
EQUIPMENT_CLASS = {"pump": "CentrifugalPump", "column": "ProcessColumn", "drum": "Vessel",
                   "exchanger": "TubularHeatExchanger", "furnace": "Furnace", "reactor": "PressureVessel",
                   "compressor": "CentrifugalCompressor", "tank": "Tank", "stream": "Vessel",
                   "analyzer": "Chimney", "generator": "AlternatingCurrentGenerator"}
SHAPE_REG = "NVR:2026-{}-A"   # symbol registration number: [standard]:[version]-[id]-[transform]
SVG = "{http://www.w3.org/2000/svg}"


def sid(*parts):
    """DEXPI ids and names: letters, digits and underscores, not starting with a digit."""
    return re.sub(r"[^A-Za-z0-9_]", "_", "_".join(str(p) for p in parts))


# ---------------------------------------------------------------------------------------------- values

class Enum(str):
    """A DataReference to an enumeration literal, e.g. Enum('Core/Diagram.FillStyle.Solid')."""


class Agg:
    def __init__(self, type_, **props):
        self.type, self.props = type_, props


class Int(int):
    pass


def point(x, y):
    return Agg("Core/Diagram.Point", X=round(float(x), 3), Y=round(float(y), 3))


def color(rgb=(0, 0, 0)):
    return Agg("Core/Diagram.Color", R=Int(rgb[0]), G=Int(rgb[1]), B=Int(rgb[2]))


def stroke(width, dash="Solid"):
    return Agg("Core/Diagram.Stroke", Color=color(), DashStyle=Enum(f"Core/Diagram.DashStyle.{dash}"),
               Width=float(width))


def mls(text):
    return Agg("Core/DataTypes.MultiLanguageString",
               SingleLanguageStrings=Agg("Core/DataTypes.SingleLanguageString", Language="en", Value=text))


class Writer:
    def __init__(self):
        self.ids = set()

    def obj(self, parent, prop, type_, id_=None):
        """New Object as a value of composition property `prop` of `parent` (None: top level)."""
        if parent is None:
            holder = self.root
        else:
            holder = next((c for c in parent.findall("Components") if c.get("property") == prop), None)
            if holder is None:
                holder = ET.SubElement(parent, "Components", property=prop)
        o = ET.SubElement(holder, "Object")
        if id_:
            assert id_ not in self.ids, id_
            self.ids.add(id_)
            o.set("id", id_)
        o.set("type", type_)
        return o

    def data(self, o, prop, *values):
        values = [v for v in values if v is not None and v != ""]
        if not values:
            return
        d = ET.SubElement(o, "Data", property=prop)
        for v in values:
            self.value(d, v)

    def value(self, d, v):
        if isinstance(v, Enum):
            ET.SubElement(d, "DataReference", data=str(v))
        elif isinstance(v, Agg):
            a = ET.SubElement(d, "AggregatedDataValue", type=v.type)
            for k, x in v.props.items():
                self.data(a, k, *(x if isinstance(x, list) else [x]))
        elif isinstance(v, bool):
            ET.SubElement(d, "Boolean").text = "true" if v else "false"
        elif isinstance(v, Int):
            ET.SubElement(d, "Integer").text = str(int(v))
        elif isinstance(v, (int, float)):
            ET.SubElement(d, "Double").text = repr(round(float(v), 6))
        elif isinstance(v, datetime):
            ET.SubElement(d, "DateTime").text = v.isoformat()
        else:
            ET.SubElement(d, "String").text = str(v)

    def ref(self, o, prop, *ids):
        ids = [i for i in ids if i]
        if ids:
            ET.SubElement(o, "References", property=prop, objects=" ".join("#" + i for i in ids))


# ---------------------------------------------------------------------------------------------- SVG -> primitives

TEXT_SIZE = {"il": 2.2, "in": 2.1, "sym": 2.6, "big": 5, "note": 1.9, "eqtag": 3.2, "eqname": 2.2, "line": 1.8,
             "h1": 9, "h2": 5, "tb-title": 4.2, "tb-sub": 3.2, "tb-small": 2.3, "tb-tiny": 1.8, "notes": 2.2,
             "tbl": 2.8}
CENTERED = {"il", "in", "sym", "mid", "eqtag", "eqname"}
WIDTH = {"thin": 0.2, "sig": 0.2, "proc": 0.5, "frame": 0.5, "bub": 0.3, "vfill": 0.25, "vclosed": 0.25, "opc": 0.4}
POSITION_TEXT = {"NO": "NormallyOpen", "NC": "NormallyClosed", "LO": "LockedOpen", "LC": "LockedClosed"}
VALVE_NAME = {"block": "block valve", "check": "check valve", "vent": "vent valve", "drain": "drain valve"}
TOKEN = re.compile(r"[MmLlHhVvAaZz]|-?(?:\d+\.?\d*|\.\d+)(?:[eE]-?\d+)?")


def arc_points(x0, y0, rx, ry, large, sweep, x1, y1, steps=12):
    """SVG elliptical arc (no rotation) from (x0, y0) to (x1, y1) as points, excluding the start."""
    dx, dy = (x0 - x1) / 2, (y0 - y1) / 2
    lam = (dx / rx) ** 2 + (dy / ry) ** 2
    if lam > 1:
        rx, ry = rx * math.sqrt(lam), ry * math.sqrt(lam)
    num = rx * rx * ry * ry - rx * rx * dy * dy - ry * ry * dx * dx
    coef = math.sqrt(max(0.0, num / (rx * rx * dy * dy + ry * ry * dx * dx)))
    if large == sweep:
        coef = -coef
    cx_, cy_ = coef * rx * dy / ry, -coef * ry * dx / rx
    cx, cy = cx_ + (x0 + x1) / 2, cy_ + (y0 + y1) / 2
    a0 = math.atan2((dy - cy_) / ry, (dx - cx_) / rx)
    a1 = math.atan2((-dy - cy_) / ry, (-dx - cx_) / rx)
    da = a1 - a0
    if sweep and da < 0:
        da += 2 * math.pi
    elif not sweep and da > 0:
        da -= 2 * math.pi
    return [(cx + rx * math.cos(a0 + da * k / steps), cy + ry * math.sin(a0 + da * k / steps))
            for k in range(1, steps + 1)]


def path_subpaths(d):
    toks = TOKEN.findall(d)
    i, cmd, cur, start, subs = 0, None, (0.0, 0.0), (0.0, 0.0), []

    def num():
        nonlocal i
        i += 1
        return float(toks[i - 1])
    while i < len(toks):
        if toks[i].isalpha():
            cmd = toks[i]
            i += 1
            if cmd in "Zz":
                if subs:
                    subs[-1][1] = True
                cur = start
                continue
        c = cmd
        if c in "Mm":
            x, y = num(), num()
            cur = (x, y) if c == "M" else (cur[0] + x, cur[1] + y)
            start = cur
            subs.append([[cur], False])
            cmd = "L" if c == "M" else "l"
            continue
        if c in "Ll":
            x, y = num(), num()
            cur = (x, y) if c == "L" else (cur[0] + x, cur[1] + y)
            subs[-1][0].append(cur)
        elif c in "Hh":
            x = num()
            cur = (x if c == "H" else cur[0] + x, cur[1])
            subs[-1][0].append(cur)
        elif c in "Vv":
            y = num()
            cur = (cur[0], y if c == "V" else cur[1] + y)
            subs[-1][0].append(cur)
        elif c in "Aa":
            rx, ry, _rot, large, sweep, x, y = (num() for _ in range(7))
            end = (x, y) if c == "A" else (cur[0] + x, cur[1] + y)
            subs[-1][0].extend(arc_points(cur[0], cur[1], rx, ry, int(large), int(sweep), *end))
            cur = end
        else:
            raise ValueError(f"unsupported path command {c} in {d}")
    return subs


def clip_segment(p, q, box):
    """Liang-Barsky clipping of segment p-q to box (x0, y0, x1, y1); None if outside."""
    (x0, y0), (x1, y1) = p, q
    dx, dy = x1 - x0, y1 - y0
    t0, t1 = 0.0, 1.0
    for pk, qk in ((-dx, x0 - box[0]), (dx, box[2] - x0), (-dy, y0 - box[1]), (dy, box[3] - y0)):
        if pk == 0:
            if qk < 0:
                return None
            continue
        t = qk / pk
        if pk < 0:
            t0 = max(t0, t)
        else:
            t1 = min(t1, t)
    if t0 > t1:
        return None
    return [(x0 + t0 * dx, y0 + t0 * dy), (x0 + t1 * dx, y0 + t1 * dy)]


def rounded_rect(x, y, w, h, r):
    if r <= 0:
        return [(x, y), (x + w, y), (x + w, y + h), (x, y + h)]
    r = min(r, w / 2, h / 2)
    pts = []
    for cx, cy, a0 in ((x + w - r, y + r, -90), (x + w - r, y + h - r, 0), (x + r, y + h - r, 90),
                       (x + r, y + r, 180)):
        pts += [(cx + r * math.cos(math.radians(a0 + 15 * k)), cy + r * math.sin(math.radians(a0 + 15 * k)))
                for k in range(7)]
    return pts


def svg_primitives(svg, texts=True):
    """The drawing's SVG subset (circle, rect, polygon, path, text, clipPath) as DEXPI primitive specs."""
    root = ET.fromstring(f'<g xmlns="http://www.w3.org/2000/svg">{svg}</g>')
    clips = {}
    for cp in root.iter(SVG + "clipPath"):
        r = cp.find(SVG + "rect")
        x, y = float(r.get("x")), float(r.get("y"))
        clips[cp.get("id")] = (x, y, x + float(r.get("width")), y + float(r.get("height")))
    out = []

    def walk(e, clip):
        for c in e:
            tag = c.tag.replace(SVG, "")
            if tag in ("defs", "title", "style"):
                continue
            cls = set((c.get("class") or "").split())
            if tag == "g":
                m = re.match(r"url\(#(.+)\)", c.get("clip-path") or "")
                walk(c, clips.get(m.group(1)) if m else clip)
                continue
            width = next((WIDTH[k] for k in WIDTH if k in cls), 0.35)
            dash = "Dash" if cls & {"dash", "sig"} else "Solid"
            fill = "Solid" if cls & {"fill", "arrow", "vclosed"} else "Transparent"
            st = {"width": width, "dash": dash, "fill": fill}
            if tag == "circle":
                r = float(c.get("r"))
                out.append(dict(st, kind="ellipse", c=(float(c.get("cx")), float(c.get("cy"))), rx=r, ry=r))
            elif tag == "rect":
                pts = rounded_rect(float(c.get("x", 0)), float(c.get("y", 0)), float(c.get("width")),
                                   float(c.get("height")), float(c.get("rx", 0)))
                out.append(dict(st, kind="polygon", pts=pts))
            elif tag == "polygon":
                nums = [float(v) for v in re.split(r"[ ,]+", c.get("points").strip())]
                out.append(dict(st, kind="polygon", pts=list(zip(nums[::2], nums[1::2]))))
            elif tag == "path":
                for pts, closed in path_subpaths(c.get("d")):
                    if clip:
                        for a, b in zip(pts, pts[1:]):
                            seg = clip_segment(a, b, clip)
                            if seg:
                                out.append(dict(st, kind="polyline", pts=seg))
                    elif closed and len(pts) >= 3:
                        out.append(dict(st, kind="polygon", pts=pts))
                    elif len(pts) >= 2:
                        out.append(dict(st, kind="polyline", pts=pts))
            elif tag == "text" and texts and (c.text or "").strip():
                size = next((TEXT_SIZE[k] for k in ("big", *TEXT_SIZE) if k in cls), 2.3)
                centered = bool(cls & CENTERED) and "text-anchor:start" not in (c.get("style") or "")
                out.append({"kind": "text", "text": c.text.strip(), "size": size,
                            "pos": (float(c.get("x")), float(c.get("y"))),
                            "align": "CenterBottom" if centered else "LeftBottom"})
    walk(root, None)
    return out


def add_primitive(w, parent, prop, p, template=None):
    if p["kind"] == "ellipse":
        o = w.obj(parent, prop, "Core/Diagram.Ellipse")
        w.data(o, "Center", point(*p["c"]))
        w.data(o, "FillStyle", Enum(f"Core/Diagram.FillStyle.{p['fill']}"))
        w.data(o, "HorizontalSemiAxis", p["rx"])
        w.data(o, "VerticalSemiAxis", p["ry"])
        w.data(o, "Rotation", 0.0)
        w.data(o, "Stroke", stroke(p["width"], p["dash"]))
    elif p["kind"] == "polygon":
        o = w.obj(parent, prop, "Core/Diagram.Polygon")
        w.data(o, "FillStyle", Enum(f"Core/Diagram.FillStyle.{p['fill']}"))
        w.data(o, "Points", *(point(x, y) for x, y in p["pts"]))
        w.data(o, "Stroke", stroke(p["width"], p["dash"]))
    elif p["kind"] == "polyline":
        o = w.obj(parent, prop, "Core/Diagram.PolyLine")
        w.data(o, "Points", *(point(x, y) for x, y in p["pts"]))
        w.data(o, "Stroke", stroke(p["width"], p["dash"]))
    else:
        o = w.obj(parent, prop, "Core/Diagram.Text")
        w.data(o, "Alignment", Enum(f"Core/Diagram.TextAlignment.{p['align']}"))
        w.data(o, "Color", color())
        w.data(o, "Font", "Arial")
        w.data(o, "Position", point(*p["pos"]))
        w.data(o, "Rotation", 0.0)
        w.data(o, "Size", float(p["size"]))
        w.data(o, "Text", p["text"])
        if template:
            t = w.obj(o, "Template", "Core/Diagram.TextTemplate")
            for frag in template:
                if isinstance(frag, tuple):
                    a = w.obj(t, "Fragments", "Core/Diagram.AttributeRepresentation")
                    w.data(a, "AttributeName", frag[1])
                    w.ref(a, "Object", frag[0])
                    w.data(a, "Type", Enum("Core/Diagram.AttributeRepresentationType.Value"))
                else:
                    lt = w.obj(t, "Fragments", "Core/Diagram.LiteralText")
                    w.data(lt, "Text", frag)
    return o


def text(text, x, y, size, centered=True):
    return {"kind": "text", "text": text, "pos": (x, y), "size": size,
            "align": "CenterBottom" if centered else "LeftBottom"}


def label_text(text, x, y, anchor, size=1.6):
    """Text anchored like the SVG: mid, start or end."""
    return {"kind": "text", "text": text, "pos": (x, y), "size": size,
            "align": {"mid": "CenterBottom", "start": "LeftBottom", "end": "RightBottom"}[anchor]}


# ---------------------------------------------------------------------------------------------- shapes

class FakeInstrument:
    def __init__(self, kind):
        self.kind, self.letters, self.number, self.stem = kind, "", "", ""
        self.pv = type("T", (), {"desc": ""})()


def hv_shape(v):
    return f"HV_{v['cls']}{'_closed' if P.is_closed(v) else ''}"


def shape_catalogue(w, em, extra=None):
    cat = w.obj(em, "ShapeCatalogues", "Core/Diagram.ShapeCatalogue", "ShapeCatalogue_NVR")
    w.data(cat, "Name", "NVR P&ID symbols")
    shapes = {}
    sources = {f"EQ_{t}": f() [0] for t, f in P.SYMBOLS.items()}
    sources.update({f"PIF_{k}": P.bubble(0, 0, FakeInstrument(k)) for k in P.KIND_TEXT})
    sources["VALVE"] = P.valve(0, 0, "")
    sources["OPC_in"] = P.offpage(0, 0, "", "in")
    sources["OPC_out"] = P.offpage(0, 0, "", "out")
    sources["ARROW"] = P.arrow(0, 0, "r")
    sources.update(extra or {})
    for name, svg in sources.items():
        s = w.obj(cat, "Shapes", "Core/Diagram.Shape", "Shape_" + name)
        w.data(s, "Name", name)
        w.data(s, "SymbolRegistrationNumber", SHAPE_REG.format(name))
        for p in svg_primitives(svg, texts=name.startswith("EQ_")):
            add_primitive(w, s, "Primitives", p)
        shapes[name] = s.get("id")
    return shapes


def shape_usage(w, parent, shape_id, x, y, rotation=0.0, scale=1.0):
    u = w.obj(parent, "Elements", "Core/Diagram.ShapeUsage")
    w.data(u, "IsMirrored", False)
    w.data(u, "Position", point(x, y))
    w.data(u, "Rotation", float(rotation))
    w.data(u, "ScaleX", float(scale))
    w.data(u, "ScaleY", float(scale))
    w.ref(u, "Shape", shape_id)
    return u


def group(w, parent, prop, represents, type_="Core/Diagram.RepresentationGroup"):
    g = w.obj(parent, prop, type_)
    if represents:
        w.ref(g, "Represents", represents)
    return g


def node_position(w, group_el, x, y, node_id=None):
    np_ = w.obj(group_el, "NodePositions", "Plant/Diagram.PipingNodePosition", sid("NP", node_id or f"{x}_{y}"))
    w.ref(np_, "Node", node_id)
    w.data(np_, "Position", point(x, y))
    return np_.get("id")


# ---------------------------------------------------------------------------------------------- plant model

def pipe_node(w, owner, node_id, size):
    n = w.obj(owner, "Nodes", "Plant/Piping.PipingNode", node_id)
    if size:
        w.data(n, "NominalDiameterRepresentation", size)
        w.data(n, "NominalDiameterNumericalValueRepresentation", size.rstrip('"'))
        w.data(n, "NominalDiameterTypeRepresentation", "NPS")
    return node_id


def fit_extent(dia, margin=10.0):
    """Shrink the diagram's MinX/MinY/MaxX/MaxY to the points it uses, plus a margin for symbols and text that
    extend beyond their anchor point."""
    xs, ys = [], []
    for agg in dia.iter("AggregatedDataValue"):
        if agg.get("type") == "Core/Diagram.Point":
            xs.append(float(agg.find("Data[@property='X']/Double").text))
            ys.append(float(agg.find("Data[@property='Y']/Double").text))
    ext = {"MinX": max(0.0, min(xs) - margin), "MinY": max(0.0, min(ys) - margin),
           "MaxX": min(float(P.W), max(xs) + margin), "MaxY": min(float(P.H), max(ys) + margin)}
    for k, v in ext.items():
        dia.find(f"Data[@property='{k}']/Double").text = repr(round(v, 3))


def export_unit(plant, area, unit, model, dwg, dwg_of_unit, today, sheet, sheets, frame=False):
    w = Writer()
    root = ET.Element("Model", name=sid(dwg), uri=f"urn:nvr:pid:{dwg}")
    w.root = root
    ET.SubElement(root, "Import", prefix="Core", source=CORE)
    ET.SubElement(root, "Import", prefix="Plant", source=PLANT)
    ext = ET.SubElement(root, "ClassExtension", name="NvrInstrument",
                        baseType="Plant/Instrumentation.ProcessInstrumentationFunction")
    for name in ("Service", "EngineeringUnit", "UpdateRate"):
        p = ET.SubElement(ext, "DataProperty", name=name, lower="0", upper="1", isOrdered="false", isUnique="true")
        ET.SubElement(p, "DataTypeReference", type="Core/DataTypes.MultiLanguageString")
    p = ET.SubElement(ext, "CompositionProperty", name="Values", lower="0", isOrdered="true")
    ET.SubElement(p, "ClassReference", type="Core/QualifiedValue")
    ext = ET.SubElement(root, "ClassExtension", name="NvrValve", baseType="Plant/Piping.OperatedValve")
    p = ET.SubElement(ext, "DataProperty", name="NormalPosition", lower="0", upper="1", isOrdered="false",
                      isUnique="true")
    ET.SubElement(p, "DataTypeReference", type="Core/DataTypes.MultiLanguageString")

    em = w.obj(None, None, "Core/EngineeringModel")
    w.data(em, "ExportDateTime", datetime.fromisoformat(today))
    w.data(em, "OriginatingSystemName", "opc-ua-sensor-simulator tools/dexpi2_export.py")
    w.data(em, "OriginatingSystemVendorName", "opc-ua-sensor-simulator")
    w.data(em, "OriginatingSystemVersion", "1")
    pm = w.obj(em, "ConceptualModel", "Plant/PlantModel", "PlantModel")

    # plant structure
    plant_id, area_id, sec_id = "Plant_NVR", sid("Area", area.id), sid("Section", unit.id)
    o = w.obj(pm, "PlantStructureItems", "Plant/PlantStructure.ProcessPlant", plant_id)
    w.data(o, "ProcessPlantIdentificationCode", "NVR")
    w.data(o, "ProcessPlantName", "Nordvik Refinery (fictional, for software testing)")
    o = w.obj(pm, "PlantStructureItems", "Plant/PlantStructure.PlantArea", area_id)
    w.data(o, "PlantAreaIdentificationCode", area.id)
    w.data(o, "PlantAreaName", area.name)
    o = w.obj(pm, "PlantStructureItems", "Plant/PlantStructure.PlantSection", sec_id)
    w.data(o, "PlantSectionIdentificationCode", unit.id)
    w.data(o, "PlantSectionName", unit.name)
    w.ref(o, "ParentStructure", plant_id)
    w.ref(o, "PlantArea", area_id)

    md = w.obj(pm, "MetaData", "Plant/Diagram.PlantMetaData", "MetaData")
    for k, v in (("DrawingNumber", dwg), ("DrawingName", "PIPING & INSTRUMENTATION DIAGRAM"),
                 ("RevisionNumber", P.REV), ("SheetNumber", str(sheet)), ("CreationDateRepresentation", today),
                 ("ProcessPlantIdentificationCode", "NVR"), ("ProcessPlantName", "Nordvik Refinery"),
                 ("PlantAreaIdentificationCode", area.id), ("PlantAreaName", area.name),
                 ("PlantSectionIdentificationCode", unit.id), ("PlantSectionName", unit.name),
                 ("SheetFormat", "A3")):
        w.data(md, k, v)
    w.data(md, "TotalNumberOfSheets", Int(sheets))
    w.data(md, "DrawingSubTitle", mls(f"{area.id} {area.name.upper()} - {unit.id} {unit.name.upper()}"))
    for k, note in enumerate(model["notes"][1:], 1):
        if note.strip() and note[0].isdigit():
            n = w.obj(pm, "Notes", "Core/Note", sid("Note", k))
            w.data(n, "LocalNoteIdentifier", note.split(".")[0])
            # continuation lines belong to the note above
            full = note
            for nxt in model["notes"][k + 1:]:
                if nxt[:1].isdigit():
                    break
                full += " " + nxt.strip()
            w.data(n, "NoteText", mls(full.split(".", 1)[1].strip()))

    # diagram
    dia = w.obj(em, "Diagram", "Core/Diagram.Diagram", "Diagram")
    w.data(dia, "BackgroundColor", color((255, 255, 255)))
    w.data(dia, "MaxX", float(P.W))
    w.data(dia, "MaxY", float(P.H))
    w.data(dia, "MinX", 0.0)
    w.data(dia, "MinY", 0.0)
    w.data(dia, "Name", dwg)
    w.ref(dia, "Represents", "PlantModel")
    extra = {}
    for ln in model["lines"]:
        for it in ln["valves"]:
            for v in ([it["branch"]["valve"]] if it["kind"] == "tee" else [it]):
                if v["kind"] != "control":
                    extra[hv_shape(v)] = P.valve_body(v["cls"], P.is_closed(v))
            if it["kind"] == "tee":
                extra["END_" + it["branch"]["end"]["kind"]] = P.end_fitting(it["branch"]["end"]["kind"], 0, 0)
        if ln.get("end"):
            extra["END_" + ln["end"]["kind"]] = P.end_fitting(ln["end"]["kind"], 0, 0)
    shapes = shape_catalogue(w, em, dict(sorted(extra.items())))
    if frame:
        border = w.obj(dia, "Groups", "Core/Diagram.Border")
        for p in svg_primitives(model["frame"]):
            add_primitive(w, border, "Elements", p)
    label = w.obj(dia, "Groups", "Core/Diagram.Label")
    for p in svg_primitives(model["notes_svg"]):
        add_primitive(w, label, "Elements", p)

    # equipment
    nozzle_node = {}       # (equipment id, 'N1'...) -> (nozzle id, node id)
    eq_groups = {}
    sizes = {}
    for ln in model["lines"]:
        if ln["label"]:
            size = ln["label"].split("-")[0]
            if ln["from"] is not None:
                sizes[(ln["from"].id, "N2")] = size
            if ln["to"] is not None:
                sizes[(ln["to"].id, "N1")] = size
    for rec in model["equipment"]:
        eq = rec["eq"]
        eid = sid("EQ", eq.id)
        o = w.obj(pm, "TaggedPlantItems", f"Plant/ProcessEquipment.{EQUIPMENT_CLASS[eq.template]}", eid)
        m = re.match(r"(\d+)-([A-Z]+)(\d+)$", eq.id)
        w.data(o, "TagName", eq.id)
        if m:
            w.data(o, "TagNamePrefix", f"{m.group(1)}-{m.group(2)}")
            w.data(o, "TagNameSequenceNumber", m.group(3))
        w.data(o, "EquipmentDescription", mls(eq.name))
        w.ref(o, "ParentStructure", sec_id)
        w.ref(o, "PlantArea", area_id)
        pid_ = w.obj(o, "PersistentIdentifiers", "Core/PersistentIdentifier")
        w.data(pid_, "Context", "OPC UA NodeId")
        w.data(pid_, "Value", f"ns={P.NS};s={eq.path}")
        g = group(w, dia, "Groups", eid)
        eq_groups[eq.id] = g
        st = w.obj(g, "Groups", "Core/Diagram.Static")
        shape_usage(w, st, shapes[f"EQ_{eq.template}"], rec["x"], rec["y"])
        lab = w.obj(g, "Groups", "Plant/Diagram.EquipmentTagNameLabel")
        add_primitive(w, lab, "Elements", text(eq.id, rec["x"], rec["top"] + 4.5, 3.2), [(eid, "TagName")])
        add_primitive(w, lab, "Elements", text(eq.name.upper(), rec["x"], rec["top"] + 7.8, 2.2))
        for key, n in (("inlet", "N1"), ("outlet", "N2")):
            if rec[key]:
                nz = w.obj(o, "Nozzles", "Plant/ProcessEquipment.ProcessNozzle", sid("NZ", eq.id, n))
                w.data(nz, "SubTagName", n)
                node = pipe_node(w, nz, sid("NODE", eq.id, n), sizes.get((eq.id, n)))
                node_position(w, g, *rec[key], node)
                nozzle_node[(eq.id, n)] = (nz.get("id"), node)
        for n, at in rec["extra_nozzles"]:
            # vent (N4) and drain (N5) nozzles on detailed units
            nz = w.obj(o, "Nozzles", "Plant/ProcessEquipment.ProcessNozzle", sid("NZ", eq.id, n))
            w.data(nz, "SubTagName", n)
            node = pipe_node(w, nz, sid("NODE", eq.id, n), P.BRANCH_SIZE)
            node_position(w, g, *at, node)
            nozzle_node[(eq.id, n)] = (nz.get("id"), node)
        rec["obj"] = o
    for ln in model["lines"]:
        if ln["fluid"] == "FG":
            eq = ln["to"]
            o = next(r["obj"] for r in model["equipment"] if r["eq"] is eq)
            nz = w.obj(o, "Nozzles", "Plant/ProcessEquipment.ProcessNozzle", sid("NZ", eq.id, "N3"))
            w.data(nz, "SubTagName", "N3")
            node = pipe_node(w, nz, sid("NODE", eq.id, "N3"), None)
            node_position(w, eq_groups[eq.id], *ln["pts"][-1], node)
            nozzle_node[(eq.id, "N3")] = (nz.get("id"), node)

    # piping
    valve_ids = {}

    def segment(pns, pns_id, n, fluid, size=None):
        seg_id = f"{pns_id}_S{n}"
        seg = w.obj(pns, "Segments", "Plant/Piping.PipingNetworkSegment", seg_id)
        w.data(seg, "FlowDirection",
               Enum("Plant/Enumerations.PipingNetworkSegmentFlowClassification.SingleFlowPipingNetworkSegment"))
        w.data(seg, "FluidCode", fluid)
        if size:
            # a vent or drain branch
            w.data(seg, "NominalDiameterRepresentation", size)
        else:
            w.data(seg, "PrimarySecondaryPipingNetworkSegment",
                   Enum("Plant/Enumerations.PrimarySecondaryPipingNetworkSegmentClassification."
                        "PrimaryPipingNetworkSegment"))
        w.data(seg, "SegmentNumber", f"S{n}")
        return seg_id, seg

    def add_valve(seg, g_seg, v, size):
        """A control, manual or check valve on a segment: (item id, node in, node out, position in, position out)."""
        rot = math.radians(v.get("rot", 0.0))
        h = v["h"]
        a = (v["x"] - h * math.cos(rot), v["y"] - h * math.sin(rot))
        b = (v["x"] + h * math.cos(rot), v["y"] + h * math.sin(rot))
        if v["kind"] == "control":
            vid = sid("V", f"{unit.id[1:]}-{v['label'].replace(' ', '')}")
            vo = w.obj(seg, "Items", f"Plant/Piping.{v['cls']}", vid)
            w.data(vo, "Operation", Enum("Plant/Enumerations.OperationClassification.ContinuousOperation"))
            w.data(vo, "PipingComponentName", "control valve")
            w.data(vo, "PipingComponentNumber", v["label"].replace(" ", ""))
            # the valve's full tag, as manual valves have it, so an interlock matrix can name it
            pi = w.obj(vo, "PersistentIdentifiers", "Core/PersistentIdentifier")
            w.data(pi, "Context", "NVR valve tag")
            w.data(pi, "Value", f"{unit.id[1:]}-{v['label'].replace(' ', '')}")
            if v.get("position_ins"):
                pi = w.obj(vo, "PersistentIdentifiers", "Core/PersistentIdentifier")
                w.data(pi, "Context", "OPC UA NodeId position")
                w.data(pi, "Value", f"ns={P.NS};s={v['position_ins'].pv.path}")
        else:
            vid = sid("V", v["tag"])
            vo = w.obj(seg, "Items", f"Plant/Piping.{v['cls']}", vid)
            w.data(vo, "PipingComponentName", VALVE_NAME[v["kind"]])
            w.data(vo, "PipingComponentNumber", v["tag"].split("-", 1)[1])
            if v["position"]:
                w.data(vo, "/NvrValve.NormalPosition", mls(POSITION_TEXT[v["position"]]))
            pi = w.obj(vo, "PersistentIdentifiers", "Core/PersistentIdentifier")
            w.data(pi, "Context", "NVR valve tag")
            w.data(pi, "Value", v["tag"])
        n1 = pipe_node(w, vo, vid + "_N1", size)
        n2 = pipe_node(w, vo, vid + "_N2", size)
        gv = group(w, g_seg, "Groups", vid)
        st = w.obj(gv, "Groups", "Core/Diagram.Static")
        if v["kind"] == "control":
            shape_usage(w, st, shapes["VALVE"], v["x"], v["y"])
            add_primitive(w, st, "Elements", text(v["label"], v["x"], v["y"] + 4.4, 1.9),
                          [(vid, "PipingComponentNumber")])
            if v["fail"]:
                ga = group(w, gv, "Groups", vid + "_ACT")
                lab = w.obj(ga, "Groups", "Plant/Diagram.FailActionLabel")
                add_primitive(w, lab, "Elements", text(v["fail"], v["x"] + 2.9, v["y"] - 2.4, 1.9, False),
                              [(vid + "_ACT", "FailActionRepresentation")])
        else:
            shape_usage(w, st, shapes[hv_shape(v)], v["x"], v["y"], rotation=round(v["rot"] % 360, 3),
                        scale=v["scale"])
            lab = w.obj(gv, "Groups", "Plant/Diagram.ValveLabel")
            lx, ly, la = v["label_pos"]
            add_primitive(w, lab, "Elements", label_text(v["label"], lx, ly, la), [(vid, "PipingComponentNumber")])
            if v["position"] in ("LO", "LC"):
                mx, my, ma = v["mark_pos"]
                add_primitive(w, lab, "Elements", label_text(v["position"], mx, my, ma))
        node_position(w, gv, *a, n1)
        node_position(w, gv, *b, n2)
        valve_ids[id(v)] = vid
        return (vid, n1, n2, a, b)

    def add_tee(seg, g_seg, t, size):
        tid = sid("TEE", t["branch"]["valve"]["tag"])
        to = w.obj(seg, "Items", "Plant/Piping.PipeTee", tid)
        w.data(to, "PipingComponentName", "branch tee")
        n1 = pipe_node(w, to, tid + "_N1", size)
        n2 = pipe_node(w, to, tid + "_N2", size)
        n3 = pipe_node(w, to, tid + "_N3", t["branch"]["size"])
        gt = group(w, g_seg, "Groups", tid)
        at = (t["x"], t["y"])
        for n in (n1, n2, n3):
            node_position(w, gt, *at, n)
        return (tid, n1, n2, at, at), n3

    def add_end(seg, g_seg, end, owner_tag, size):
        eid = sid("END", owner_tag)
        o = w.obj(seg, "Items", f"Plant/Piping.{end['kind']}", eid)
        w.data(o, "PipingComponentName", "drain funnel" if end["kind"] == "Funnel" else "vent")
        node = pipe_node(w, o, eid + "_N", size)
        ge = group(w, g_seg, "Groups", eid)
        shape_usage(w, w.obj(ge, "Groups", "Core/Diagram.Static"), shapes["END_" + end["kind"]], end["x"], end["y"])
        at = (end["x"], end["y"])
        node_position(w, ge, *at, node)
        return (eid, node, None, at, None)

    def connect(seg, seg_id, g_seg, chain, pts, arrow):
        """Pipes between consecutive items; bends of the centre line become inner points."""
        for j in range(len(chain) - 1):
            src, dst = chain[j], chain[j + 1]
            pipe_id = sid(seg_id, "P", j + 1)
            pipe = w.obj(seg, "Connections", "Plant/Piping.Pipe", pipe_id)
            w.ref(pipe, "SourceItem", src[0])
            w.ref(pipe, "SourceNode", src[2])
            w.ref(pipe, "TargetItem", dst[0])
            w.ref(pipe, "TargetNode", dst[1])
            start, end = src[4], dst[3]
            inner = P.cut(pts, P.along(pts, start), P.along(pts, end))[1:-1]
            gp = group(w, g_seg, "Groups", pipe_id)
            st = w.obj(gp, "Groups", "Core/Diagram.Static")
            cl = w.obj(st, "Elements", "Core/Diagram.ConnectorLine")
            w.data(cl, "InnerPoints", *(point(*q) for q in inner))
            w.ref(cl, "Source", src[5] if len(src) > 5 else sid("NP", src[2]))
            w.ref(cl, "Target", sid("NP", dst[1]))
            w.data(cl, "Stroke", stroke(0.5 if arrow else 0.35))
            if arrow and j == len(chain) - 2:
                last = ([start] + inner + [end])[-2:]
                ang = math.degrees(math.atan2(last[1][1] - last[0][1], last[1][0] - last[0][0]))
                shape_usage(w, st, shapes["ARROW"], *end, rotation=round(ang % 360, 3))
        w.ref(seg, "SourceItem", chain[0][0])
        w.ref(seg, "SourceNode", chain[0][2])
        w.ref(seg, "TargetItem", chain[-1][0])
        w.ref(seg, "TargetNode", chain[-1][1])

    for k, ln in enumerate(model["lines"], 1):
        pns_id = sid("PNS", unit.id, k)
        pns = w.obj(pm, "PipingNetworkSystems", "Plant/Piping.PipingNetworkSystem", pns_id)
        size = ln["label"].split("-")[0] if ln["label"] else ln.get("size")
        fluid = ln["label"].split("-")[1] if ln["label"] else ln["fluid"]
        w.data(pns, "FluidCode", fluid)
        w.data(pns, "LineNumber", ln["label"])
        if size:
            w.data(pns, "NominalDiameterNumericalValueRepresentation", size.rstrip('"'))
            w.data(pns, "NominalDiameterRepresentation", size)
            w.data(pns, "NominalDiameterTypeRepresentation", "NPS")
        seg_id, seg = segment(pns, pns_id, 1, fluid, ln.get("size"))
        g_sys = group(w, dia, "Groups", pns_id)
        if ln.get("label_pos"):
            lab = w.obj(g_sys, "Groups", "Plant/Diagram.PipingNetworkSystemLabel")
            add_primitive(w, lab, "Elements", text(ln["label"], *ln["label_pos"], 1.8), [(pns_id, "LineNumber")])
        g_seg = group(w, g_sys, "Groups", seg_id)

        # the chain of items along the line: (item id, node in, node out, position in, position out)
        pts = list(ln["pts"])
        chain, branches = [], []
        op = ln["offpage"]
        if ln["from"] is not None:
            nz, node = nozzle_node[(ln["from"].id, ln.get("from_nozzle", "N2"))]
            chain.append((nz, None, node, None, pts[0]))
        elif op and op["side"] == "in":
            chain.append(offpage(w, seg, g_seg, shapes, dwg, op, pts[0], size))
        else:
            # fuel gas supply: drawn from a free end
            free = node_position(w, g_seg, *pts[0], None)
            chain.append((None, None, None, None, pts[0], free))
        for it in ln["valves"]:
            if it["kind"] == "tee":
                item, n3 = add_tee(seg, g_seg, it, size)
                chain.append(item)
                branches.append((it, item, n3))
            else:
                chain.append(add_valve(seg, g_seg, it, size))
        if ln["to"] is not None:
            nz, node = nozzle_node[(ln["to"].id, "N3" if ln["fluid"] == "FG" else "N1")]
            chain.append((nz, node, None, pts[-1], None))
        elif ln.get("end"):
            chain.append(add_end(seg, g_seg, ln["end"], ln["valves"][-1]["tag"], size))
        else:
            chain.append(offpage(w, seg, g_seg, shapes, dwg, op, pts[-1], size))
        if ln.get("text"):
            st = w.obj(g_seg, "Groups", "Core/Diagram.Static")
            add_primitive(w, st, "Elements", text(ln["text"][0], ln["text"][1], ln["text"][2], 1.9, False))
        connect(seg, seg_id, g_seg, chain, pts, arrow=not ln.get("end"))

        # vent and drain branches from tees on this line: one more segment each
        for n, (t, item, n3) in enumerate(branches, 2):
            br = t["branch"]
            bseg_id, bseg = segment(pns, pns_id, n, fluid, br["size"])
            g_b = group(w, g_sys, "Groups", bseg_id)
            bchain = [(item[0], None, n3, None, item[3]), add_valve(bseg, g_b, br["valve"], br["size"]),
                      add_end(bseg, g_b, br["end"], br["valve"]["tag"], br["size"])]
            connect(bseg, bseg_id, g_b, bchain, br["pts"], arrow=False)

    # instrumentation
    for rec in model["instruments"]:
        ins, eq = rec["ins"], rec["eq"]
        pif_id = sid("PIF", ins.stem)
        f = w.obj(pm, "ProcessInstrumentationFunctions", "Plant/Instrumentation.ProcessInstrumentationFunction",
                  pif_id)
        cat, mod, funcs = P.isa_parts(ins.letters)
        w.data(f, "ProcessInstrumentationFunctionCategory", cat)
        w.data(f, "ProcessInstrumentationFunctionModifier", mod)
        w.data(f, "ProcessInstrumentationFunctions", funcs)
        w.data(f, "ProcessInstrumentationFunctionNumber", ins.number)
        if ins.kind != "lv":
            w.data(f, "Location", Enum("Plant/Enumerations.LocationClassification.CentralLocation"))
        w.ref(f, "ParentStructure", sec_id)
        w.ref(f, "PlantArea", area_id)
        pi = w.obj(f, "PersistentIdentifiers", "Core/PersistentIdentifier")
        w.data(pi, "Context", "NVR instrument tag")
        w.data(pi, "Value", ins.stem)
        for t in ins.tags:
            pi = w.obj(f, "PersistentIdentifiers", "Core/PersistentIdentifier")
            w.data(pi, "Context", f"OPC UA NodeId {t.name.rsplit('_', 1)[1]}")
            w.data(pi, "Value", f"ns={P.NS};s={t.path}")
        pv = ins.pv
        w.data(f, "/NvrInstrument.Service", mls(pv.desc))
        w.data(f, "/NvrInstrument.EngineeringUnit", mls(pv.eu) if pv.eu else None)
        w.data(f, "/NvrInstrument.UpdateRate", mls(pv.rate))
        if pv.vtype != "Boolean":
            qualified(w, f, pv.lo, "Rated", "LowerLimit", f"Range low {P.fmt(pv.lo)} {pv.eu}")
            qualified(w, f, pv.hi, "Rated", "UpperLimit", f"Range high {P.fmt(pv.hi)} {pv.eu}")
            if ins.kind not in ("cv", "status"):
                qualified(w, f, pv.base, "Operating", "Normal", f"Normal {P.fmt(pv.base)} {pv.eu}")
            if ins.kind in ("pv", "loop") and not pv.params.get("tracks"):
                lim = limit_levels([pv.base], [pv.lo], [pv.hi])
                for key, name, rng in ((-2, "LL", "LowerLimit"), (-1, "L", "LowerLimit"), (1, "H", "UpperLimit"),
                                       (2, "HH", "UpperLimit")):
                    v = float(lim[key][0])
                    if not math.isinf(v):
                        qualified(w, f, v, "Alarm", rng, f"{name} {P.fmt(v)} {pv.eu}")

        g = group(w, dia, "Groups", pif_id)
        st = w.obj(g, "Groups", "Core/Diagram.Static")
        shape_usage(w, st, shapes[f"PIF_{ins.kind}"], rec["x"], rec["y"])
        lab = w.obj(g, "Groups", "Plant/Diagram.ProcessInstrumentationFunctionLabel")
        add_primitive(w, lab, "Elements", text(ins.letters, rec["x"], rec["y"] - 1, 2.2),
                      [(pif_id, "ProcessInstrumentationFunctionCategory"),
                       (pif_id, "ProcessInstrumentationFunctionModifier"),
                       (pif_id, "ProcessInstrumentationFunctions")])
        add_primitive(w, lab, "Elements", text(ins.number, rec["x"], rec["y"] + 3.3, 2.1),
                      [(pif_id, "ProcessInstrumentationFunctionNumber")])

        leader = {"kind": "polyline", "pts": rec["leader"], "width": 0.2, "dash": "Solid", "fill": "Transparent"}
        if ins.kind in ("pv", "loop", "status"):
            if rec.get("valve"):
                # valve position transmitter: sensing location is the control valve itself
                nz_id = valve_ids[id(rec["valve"])]
            else:
                eq_obj = next(r["obj"] for r in model["equipment"] if r["eq"] is eq)
                nz_id = sid("NZ", eq.id, "I", ins.number, ins.letters)
                nz = w.obj(eq_obj, "Nozzles", "Plant/ProcessEquipment.InstrumentNozzle", nz_id)
                w.data(nz, "SubTagName", f"{cat}{mod}{ins.number}")
            sg_id = pif_id + "_PSGF"
            s = w.obj(f, "ProcessSignalGeneratingFunctions", "Plant/Instrumentation.ProcessSignalGeneratingFunction",
                      sg_id)
            w.data(s, "ProcessSignalGeneratingFunctionNumber",
                   f"{cat}{mod}{'S' if cat == 'X' else 'T'}{ins.number}")
            w.ref(s, "SensingLocation", nz_id)
            ml_id = pif_id + "_ML"
            ml = w.obj(f, "SignalConveyingFunctions", "Plant/Instrumentation.MeasuringLineFunction", ml_id)
            w.ref(ml, "Source", sg_id)
            w.ref(ml, "Target", pif_id)
            gm = group(w, g, "Groups", ml_id)
            add_primitive(w, w.obj(gm, "Groups", "Core/Diagram.Static"), "Elements", leader)
        else:
            add_primitive(w, st, "Elements", leader)

        valves = [v for v in model["valves"] if v["ins"] is ins]
        sig = {"kind": "polyline", "pts": rec["signal"], "width": 0.2, "dash": "Dash", "fill": "Transparent"}
        for v in valves:
            vid = valve_ids[id(v)]
            num = v["label"].replace(" ", "")
            af_id = pif_id + "_AF"
            af = w.obj(f, "ActuatingFunctions", "Plant/Instrumentation.ActuatingFunction", af_id)
            w.data(af, "ActuatingFunctionNumber", num)
            w.ref(af, "Systems", vid + "_AS")
            sc_id = pif_id + "_SC"
            sc = w.obj(f, "SignalConveyingFunctions", "Plant/Instrumentation.SignalConveyingFunction", sc_id)
            w.ref(sc, "Source", pif_id)
            w.ref(sc, "Target", af_id)
            gs = group(w, g, "Groups", sc_id)
            add_primitive(w, w.obj(gs, "Groups", "Core/Diagram.Static"), "Elements", sig)
            a = w.obj(pm, "ActuatingSystems", "Plant/Instrumentation.ActuatingSystem", vid + "_AS")
            w.data(a, "ActuatingSystemNumber", num)
            ca = w.obj(a, "ControlledActuator", "Plant/Instrumentation.ControlledActuator", vid + "_ACT")
            w.data(ca, "DeviceTypeName", "general")
            if v["fail"]:
                fa = P.DEXPI_FAIL_ACTION[v["fail"]]
                w.data(ca, "FailAction", Enum(f"Plant/Enumerations.FailActionClassification.{fa}"))
                w.data(ca, "FailActionRepresentation", v["fail"])
            ovr = w.obj(a, "OperatedValveReference", "Plant/Instrumentation.OperatedValveReference")
            w.ref(ovr, "Valve", vid)
        if not valves and rec["signal"]:
            add_primitive(w, st, "Elements", sig)
        if ins.kind == "loop":
            lf = w.obj(pm, "InstrumentationLoopFunctions", "Plant/Instrumentation.InstrumentationLoopFunction",
                       sid("LOOP", ins.stem))
            w.data(lf, "InstrumentationLoopFunctionNumber", ins.stem)
            w.ref(lf, "ProcessInstrumentationFunctions", pif_id)
    if not frame:
        fit_extent(dia)
    return root, w


def qualified(w, f, value, scope, rng, display):
    q = w.obj(f, "/NvrInstrument.Values", "Core/QualifiedValue")
    w.data(q, "Value", float(value))
    w.data(q, "DisplayText", display.strip())
    w.data(q, "Scope", Enum(f"Core/DataTypes.Scope.{scope}"))
    w.data(q, "Range", Enum(f"Core/DataTypes.QuantityRange.{rng}"))


def offpage(w, seg, g_seg, shapes, dwg, op, at, size):
    side = op["side"]
    cls = "FlowInPipeOffPageConnector" if side == "in" else "FlowOutPipeOffPageConnector"
    cid = sid("OPC", dwg, side.upper())
    c = w.obj(seg, "Items", f"Plant/Piping.{cls}", cid)
    number = f"{dwg}-{side.upper()}"
    w.data(c, "PipeConnectorNumber", number)
    w.data(c, "PipeConnectorDescription", mls(op["text"].replace("\n", " ")))
    node = pipe_node(w, c, cid + "_N", size)
    if op["drawing"]:
        r = w.obj(c, "ConnectorReference", "Plant/Piping.PipeOffPageConnectorReferenceByNumber")
        w.data(r, "ReferencedDrawingNumber", op["drawing"])
        w.data(r, "ReferencedConnectorNumber", f"{op['drawing']}-{'OUT' if side == 'in' else 'IN'}")
    g = group(w, g_seg, "Groups", cid)
    st = w.obj(g, "Groups", "Core/Diagram.Static")
    shape_usage(w, st, shapes[f"OPC_{side}"], op["x"], op["y"])
    lab = w.obj(g, "Groups", "Plant/Diagram.OffPageConnectorDescriptionLabel")
    for p in svg_primitives(P.offpage(op["x"], op["y"], op["text"], side)):
        if p["kind"] == "text":
            add_primitive(w, lab, "Elements", p)
    node_position(w, g, *at, node)
    # (item, node in, node out, position in, position out)
    return (cid, node, node, at, at)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--seed", type=int, default=42, help="must match the server's --seed")
    ap.add_argument("--out", default=str(ROOT / "docs" / "pid" / "dexpi2"))
    ap.add_argument("--date", default=datetime.now().date().isoformat(), help="issue date")
    ap.add_argument("--frame", action="store_true",
                    help="draw the A3 drawing frame and title block (default: diagram only, fitted to the content)")
    args = ap.parse_args()

    plant = load_plant(args.config, trains=1, seed=args.seed)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    units = [(a, u) for a in plant.areas for u in a.units]
    dwg_of_unit = {u.path: f"NVR-PID-{u.id[1:]}-01" for _, u in units}
    sheets = 2 + len(units) + 1
    connectors = {}
    for k, (area, unit) in enumerate(units):
        prev_u, next_u = P.neighbours(area, unit)
        dwg = dwg_of_unit[unit.path]
        _, _, model = P.unit_sheet(plant, area, unit, unit.id[1:], dwg, dwg_of_unit, prev_u, next_u, 3 + k,
                                   sheets, args.date)
        root, w = export_unit(plant, area, unit, model, dwg, dwg_of_unit, args.date, 3 + k, sheets,
                              frame=args.frame)
        for o in root.iter("Object"):
            if o.get("type", "").endswith("PipeOffPageConnector"):
                num = o.find("Data[@property='PipeConnectorNumber']/String").text
                ref = o.find(".//Data[@property='ReferencedConnectorNumber']/String")
                connectors[num] = ref.text if ref is not None else None
        ET.indent(root, space=" ")
        path = out / f"{dwg}.xml"
        ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)
        print(f"{path.name}: {len(model['equipment'])} equipment, {len(model['lines'])} lines, "
              f"{len(model['instruments'])} instruments, {path.stat().st_size // 1024} kB")
    for num, target in connectors.items():
        assert target is None or connectors.get(target) == num, f"off-page connector {num} -> {target} not paired"
    print(f"Wrote {len(units)} DEXPI 2.0.1 files to {out}")


if __name__ == "__main__":
    main()
