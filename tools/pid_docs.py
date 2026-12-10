"""Generates P&ID documentation for the Nordvik Refinery from plant.yaml (one train).

Output (default docs/pid/):
  NVR-PID.html             all sheets plus the instrument index, print ready (A3 landscape)
  NVR-PID.pdf              the same as PDF, printed with a local Edge or Chrome (skip with --no-pdf)
  sheets/*.svg             one file per drawing
  instrument-index.csv     every instrument with its OPC UA NodeIds, ranges and alarm limits

Tags, ranges, normal values and alarm limits come from the same model as the server, so the drawings
match what a client reads over OPC UA (same --config and --seed).
"""

import argparse
import csv
import xml.etree.ElementTree as ET
import html
import math
import shutil
import subprocess
import sys
import zlib
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from simulator.alarms import limit_levels  # noqa: E402
from simulator.plant import DEFAULT_CONFIG, load_plant  # noqa: E402

NS = 2  # namespace index the server registers its namespace at
W, H = 420, 297  # A3 landscape, mm
DRAW = (15, 15, 405, 240)  # drawing area x0, y0, x1, y1
REV = "A"

KIND_TEXT = {"loop": "Control loop", "pv": "Indicator", "status": "Status", "cv": "Calculated", "lv": "Lab result"}
VALVE_LOOPS = {"FIC": "FV", "LIC": "LV", "PIC": "PV"}
FLOW_RANK = {"exchanger": 1, "furnace": 2, "reactor": 3, "compressor": 4, "column": 5, "drum": 6, "pump": 7,
             "tank": 8, "stream": 9, "analyzer": 10, "generator": 11}
NOT_IN_LINE = {"analyzer", "generator"}
LINE_CODE = {"A10": "P", "A20": "P", "A30": "P", "A40": "P", "A50": "U", "A60": "P", "A70": "WW"}
PIPE_SIZES = ['3"', '4"', '6"', '8"', '10"', '12"']


def esc(s):
    return html.escape(str(s), quote=True)


def fmt(v):
    if v is None or (isinstance(v, float) and math.isinf(v)):
        return ""
    return f"{v:.4g}"


# ---------------------------------------------------------------------------------------------- symbols
# Each returns (svg, bbox, inlet, outlet) in mm relative to the equipment centre.

def _pump():
    s = ('<circle cx="0" cy="0" r="7"/><path d="M0,-7 H9"/><path d="M-5,5 L-8,10 H8 L5,5"/>'
         '<path d="M-3.5,-3 L3.5,0 L-3.5,3" class="thin"/>')
    return s, (-8, -8, 9, 10), (-7, 0), (9, -7)


def _column():
    trays = "".join(f'<path d="M-8,{y} H8" class="dash"/>' for y in range(-17, 18, 5))
    return f'<rect x="-8" y="-25" width="16" height="50" rx="7"/>{trays}', (-8, -25, 8, 25), (-8, 6), (8, -19)


def _drum():
    return ('<rect x="-14" y="-7" width="28" height="14" rx="7"/><path d="M-8,4 H8" class="thin dash"/>',
            (-14, -7, 14, 7), (-14, 0), (14, 0))


def _exchanger():
    return ('<circle cx="0" cy="0" r="8"/><path d="M-8,0 L-4,-4 L0,4 L4,-4 L8,0" class="thin"/>',
            (-8, -8, 8, 8), (-8, 0), (8, 0))


def _furnace():
    coil = '<path d="M-8,12 V-8 H-3 V8 H2 V-8 H7 V12" class="thin"/>'
    burners = "".join(f'<path d="M{x - 2},15 L{x},11 L{x + 2},15" class="thin"/>' for x in (-6, 0, 6))
    s = ('<path d="M-13,15 V-12 L-5,-20 H5 L13,-12 V15 Z"/><rect x="-3" y="-32" width="6" height="12"/>'
         + coil + burners)
    return s, (-13, -32, 13, 15), (-13, -4), (13, -4)


def _reactor():
    hatch = "".join(f'<path d="M{x},10 L{x + 8},-8" class="thin"/>' for x in range(-13, 10, 4))
    s = ('<defs><clipPath id="bed"><rect x="-9" y="-8" width="18" height="18"/></clipPath></defs>'
         f'<g clip-path="url(#bed)">{hatch}</g><path d="M-9,-8 H9 M-9,10 H9" class="thin"/>'
         '<rect x="-9" y="-20" width="18" height="40" rx="6"/>')
    return s, (-9, -20, 9, 20), (-9, -14), (9, 14)


def _compressor():
    s = ('<path d="M-10,-9 L10,-4 V4 L-10,9 Z"/><path d="M0,6.5 V12" class="thin"/>'
         '<circle cx="0" cy="16" r="4"/><text x="0" y="17.1" class="sym">M</text>')
    return s, (-10, -9, 10, 20), (-10, 0), (10, 0)


def _tank():
    return ('<path d="M-15,-8 L0,-14 L15,-8"/><rect x="-15" y="-8" width="30" height="22"/>',
            (-15, -14, 15, 14), (-15, 10), (15, 10))


def _stream():
    s = ('<path d="M-6,0 H6"/><path d="M0,0 V7" class="thin"/>'
         '<path d="M-1.6,7 L1.6,10 M1.6,7 L-1.6,10" class="thin"/><circle cx="0" cy="0" r="1.2" class="fill"/>'
         '<text x="3" y="11" class="note">SC</text>')
    return s, (-6, -3, 6, 11), (-6, 0), (6, 0)


def _analyzer():
    s = ('<rect x="-4" y="-30" width="8" height="50"/><path d="M4,-5 H7" class="thin"/>'
         '<rect x="7" y="-8" width="7" height="6"/><text x="10.5" y="-3.9" class="sym">AE</text>'
         '<path d="M-14,15 H-4"/><text x="-14" y="13" class="note">FLUE GAS</text>')
    return s, (-4, -30, 14, 20), None, None


def _generator():
    s = ('<path d="M-22,-8 L-8,-5 V5 L-22,8 Z"/><path d="M-8,0 H-3" class="thin"/>'
         '<circle cx="6" cy="0" r="9"/><text x="6" y="1.6" class="sym big">G</text>'
         '<path d="M-30,0 H-22"/><text x="-30" y="-2" class="note">FG</text>'
         '<path d="M15,0 H20" class="thin"/><text x="21" y="1" class="note">11 kV</text>')
    return s, (-22, -9, 15, 9), None, None


SYMBOLS = {"pump": _pump, "column": _column, "drum": _drum, "exchanger": _exchanger, "furnace": _furnace,
           "reactor": _reactor, "compressor": _compressor, "tank": _tank, "stream": _stream,
           "analyzer": _analyzer, "generator": _generator}


# ---------------------------------------------------------------------------------------------- instruments

class Instrument:
    def __init__(self, eq, stem, letters, number, kind, tags):
        self.eq, self.stem, self.letters, self.number, self.kind, self.tags = eq, stem, letters, number, kind, tags
        self.pv = tags[0]

    @property
    def signals(self):
        return "/".join(t.name.rsplit("_", 1)[1] for t in self.tags)


def isa_parts(letters):
    """ISA 5.1 letters -> (measured variable, variable modifier, succeeding functions): PDI -> P, D, I."""
    first, rest = letters[0], letters[1:]
    if rest[:1] in ("D", "F", "Q") and first in ("P", "T", "F", "L") and len(rest) > 1:
        return first, rest[0], rest[1:]
    return first, "", rest


def instruments_of(eq):
    groups = {}
    for t in eq.tags:
        stem = t.name.rsplit("_", 1)[0]
        groups.setdefault(stem, []).append(t)
    out = []
    for stem, tags in groups.items():
        p = tags[0].params
        kind = "loop" if len(tags) > 1 else tags[0].kind
        out.append(Instrument(eq, stem, p["isa"], stem[-3:], kind, tags))
    return out


def bubble(x, y, ins):
    letters, num = esc(ins.letters), esc(ins.number)
    title = f"<title>{esc(ins.stem)} {esc(ins.pv.desc)}</title>"
    if ins.kind == "cv":
        pts = " ".join(f"{x + 5 * math.cos(a):.2f},{y + 5 * math.sin(a):.2f}"
                       for a in (math.pi / 3 * k for k in range(6)))
        shape = f'<polygon points="{pts}" class="bub"/>'
    elif ins.kind == "lv":
        shape = f'<circle cx="{x}" cy="{y}" r="4.5" class="bub dash"/>'
    else:
        shape = f'<circle cx="{x}" cy="{y}" r="4.5" class="bub"/>'
        if ins.kind == "loop":
            shape = f'<rect x="{x - 4.5}" y="{y - 4.5}" width="9" height="9" class="bub"/>' + shape
    line = "" if ins.kind == "lv" else f'<path d="M{x - 4.5},{y} H{x + 4.5}" class="thin"/>'
    return (f'<g class="ins" data-tag="{esc(ins.stem)}">{title}{shape}{line}'
            f'<text x="{x}" y="{y - 1}" class="il">{letters}</text>'
            f'<text x="{x}" y="{y + 3.3}" class="in">{num}</text></g>')


FAIL_ACTIONS = {"FC": "FAIL CLOSED", "FO": "FAIL OPEN", "FL": "FAIL LAST"}
DEXPI_FAIL_ACTION = {"FC": "FailClose", "FO": "FailOpen", "FL": "FailRetainPosition"}   # FailActionClassification


def valve_spec(ins):
    """(DEXPI valve class, fail action FC/FO/FL or None) of a loop's control valve, from plant.yaml."""
    p = ins.pv.params
    fail = p.get("fail")
    if fail is not None and fail not in FAIL_ACTIONS:
        raise ValueError(f"{ins.stem}: fail must be one of {', '.join(FAIL_ACTIONS)}, not {fail!r}")
    return p.get("valve", "GlobeValve"), fail


def valve(x, y, label, fail=None, halo=False):
    # ISA 5.1: fail action written next to the actuator; halo keeps the tag readable over a connection line
    fa = f'<text x="{x + 2.9}" y="{y - 2.4}" class="note">{esc(fail)}</text>' if fail else ""
    return (f'<g class="valve"><path d="M{x - 2.5},{y - 1.8} L{x + 2.5},{y + 1.8} V{y - 1.8} L{x - 2.5},{y + 1.8} Z" '
            f'class="vfill"/><path d="M{x},{y} V{y - 4}" class="thin"/>'
            f'<path d="M{x - 2.5},{y - 4} A2.5,2.5 0 0 1 {x + 2.5},{y - 4} Z" class="vfill"/>{fa}'
            f'<text x="{x}" y="{y + 4.4}" class="note mid{" halo" if halo else ""}">{esc(label)}</text></g>')


# ---------------------------------------------------------------------------------------------- sheets

def frame(dwg_no, title1, title2, sheet, sheets, today):
    x0, y0, x1, y1 = 10, 10, W - 10, H - 10
    tb_x, tb_y = 250, 247
    s = [f'<rect x="{x0}" y="{y0}" width="{x1 - x0}" height="{y1 - y0}" class="frame"/>',
         f'<rect x="{tb_x}" y="{tb_y}" width="{x1 - tb_x}" height="{y1 - tb_y}" class="frame"/>',
         f'<path d="M{tb_x},{tb_y + 11} H{x1} M{tb_x},{tb_y + 25} H{x1} M{tb_x + 95},{tb_y + 25} V{y1} '
         f'M{tb_x + 125},{tb_y + 25} V{y1} M{tb_x + 95},{tb_y + 32} H{x1}" class="thin"/>',
         f'<text x="{tb_x + 3}" y="{tb_y + 5}" class="tb-small">NORDVIK REFINERY (NVR)</text>',
         f'<text x="{tb_x + 3}" y="{tb_y + 9.2}" class="tb-small">FICTIONAL PLANT - FOR SOFTWARE TESTING ONLY</text>',
         f'<text x="{tb_x + 3}" y="{tb_y + 17}" class="tb-title">{esc(title1)}</text>',
         f'<text x="{tb_x + 3}" y="{tb_y + 22.5}" class="tb-sub">{esc(title2)}</text>',
         f'<text x="{tb_x + 3}" y="{tb_y + 29}" class="tb-small">DRAWING NO.</text>',
         f'<text x="{tb_x + 3}" y="{tb_y + 36}" class="tb-title">{esc(dwg_no)}</text>',
         f'<text x="{tb_x + 98}" y="{tb_y + 29}" class="tb-small">REV</text>',
         f'<text x="{tb_x + 110}" y="{tb_y + 37}" class="tb-title mid">{REV}</text>',
         f'<text x="{tb_x + 128}" y="{tb_y + 29}" class="tb-small">SCALE NTS</text>',
         f'<text x="{tb_x + 128}" y="{tb_y + 36.5}" class="tb-small">SHEET {sheet} OF {sheets}</text>',
         f'<text x="{tb_x + 98}" y="{tb_y + 37}" class="tb-small"></text>',
         f'<text x="{tb_x + 3}" y="{tb_y + 39.5}" class="tb-tiny">ISSUED {today} - GENERATED FROM plant.yaml</text>']
    return "".join(s)


def svg_doc(body):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}mm" height="{H}mm" '
            f'class="sheet">{STYLE}<rect width="{W}" height="{H}" fill="#fff"/>{body}</svg>')


STYLE = """<style>
.sheet{font-family:Arial,Helvetica,sans-serif}
.sheet *{fill:none;stroke:#000;stroke-width:0.35}
.sheet text{fill:#000;stroke:none;font-size:2.3px}
.sheet .thin{stroke-width:0.2}
.sheet .dash{stroke-dasharray:1.2 0.8}
.sheet .sig{stroke-width:0.2;stroke-dasharray:1.5 0.7}
.sheet .frame{stroke-width:0.5}
.sheet .fill{fill:#000}
.sheet .bub{fill:#fff;stroke-width:0.3}
.sheet .vfill{fill:#fff;stroke-width:0.25}
.sheet .vclosed{fill:#000;stroke-width:0.25}
.sheet .br{stroke-width:0.35}
.sheet .hvl{font-size:1.6px}
.sheet .halo{paint-order:stroke;stroke:#fff;stroke-width:0.6px;stroke-linejoin:round}
.sheet .start{text-anchor:start}
.sheet .end{text-anchor:end}
.sheet .proc{stroke-width:0.5}
.sheet .arrow{fill:#000;stroke:none}
.sheet .il{font-size:2.2px;font-weight:bold;text-anchor:middle}
.sheet .in{font-size:2.1px;text-anchor:middle}
.sheet .sym{font-size:2.6px;text-anchor:middle;font-weight:bold}
.sheet .big{font-size:5px}
.sheet .note{font-size:1.9px}
.sheet .mid{text-anchor:middle}
.sheet .eqtag{font-size:3.2px;font-weight:bold;text-anchor:middle}
.sheet .eqname{font-size:2.2px;text-anchor:middle}
.sheet .line{font-size:1.8px}
.sheet .opc{fill:#fff;stroke-width:0.4}
.sheet .h1{font-size:9px;font-weight:bold}
.sheet .h2{font-size:5px}
.sheet .tb-title{font-size:4.2px;font-weight:bold}
.sheet .tb-sub{font-size:3.2px}
.sheet .tb-small{font-size:2.3px}
.sheet .tb-tiny{font-size:1.8px}
.sheet .notes{font-size:2.2px}
.sheet .tbl{font-size:2.8px}
</style>"""


def arrow(x, y, direction="r"):
    d = {"r": f"M{x},{y} l-2.2,-1.1 v2.2 z", "l": f"M{x},{y} l2.2,-1.1 v2.2 z",
         "d": f"M{x},{y} l-1.1,-2.2 h2.2 z", "u": f"M{x},{y} l-1.1,2.2 h2.2 z"}[direction]
    return f'<path d="{d}" class="arrow"/>'


def polyline(pts, cls="proc", end_arrow=True):
    d = "M" + " L".join(f"{x:.2f},{y:.2f}" for x, y in pts)
    s = f'<path d="{d}" class="{cls}"/>'
    if end_arrow and len(pts) >= 2:
        (xa, ya), (xb, yb) = pts[-2], pts[-1]
        direction = "r" if xb > xa else "l" if xb < xa else "d" if yb > ya else "u"
        s += arrow(xb, yb, direction)
    return s


def offpage(x, y, text, side):
    """Off-page connector arrow: side 'in' points right at the left edge, 'out' at the right edge."""
    w, h = 26, 6
    if side == "in":
        pts = f"{x},{y - h / 2} {x + w - 3},{y - h / 2} {x + w},{y} {x + w - 3},{y + h / 2} {x},{y + h / 2}"
        tx = x + (w - 3) / 2
    else:
        pts = f"{x - w},{y - h / 2} {x - 3},{y - h / 2} {x},{y} {x - 3},{y + h / 2} {x - w},{y + h / 2}"
        tx = x - w + (w - 3) / 2
    lines = text.split("\n")
    t = "".join(f'<text x="{tx}" y="{y - 0.6 + 2.2 * i}" class="note mid">{esc(s)}</text>'
                for i, s in enumerate(lines))
    return f'<polygon points="{pts}" class="opc"/>{t}'


# ---------------------------------------------------------------------------------------------- piping details
# Detailed units (plant.yaml) also show manual valves, check valves, vents and drains.

POSITIONS = {"NO": "NORMALLY OPEN", "NC": "NORMALLY CLOSED", "LO": "LOCKED OPEN", "LC": "LOCKED CLOSED"}
PIPING_TYPES = {"block", "check", "vent", "drain"}
HALF = {"control": 3.5, "block": 3.0, "check": 3.0, "vent": 1.5, "drain": 1.5}   # half pitch along a line, mm
BRANCH_SIZE = '3/4"'


def valve_body(cls, closed=False):
    """Manual or check valve body in local coordinates, flow from left to right, about 4.4 x 3.2 mm."""
    if cls.endswith("CheckValve"):
        return ('<path d="M-2.2,-1.6 L2.2,0 L-2.2,1.6 Z" class="vfill"/>'
                '<path d="M2.2,-1.6 V1.6" class="thin"/>')
    s = f'<path d="M-2.2,-1.6 L2.2,1.6 V-1.6 L-2.2,1.6 Z" class="{"vclosed" if closed else "vfill"}"/>'
    if "Ball" in cls:
        s += '<circle cx="0" cy="0" r="0.8" class="vfill"/>'
    elif "Globe" in cls:
        s += '<circle cx="0" cy="0" r="0.5" class="fill"/>'
    return s


def is_closed(mv):
    return mv["position"] in ("NC", "LC")


def manual_valve(mv):
    x, y = mv["x"], mv["y"]
    title = f'{mv["tag"]} {mv["cls"]}' + (f' {POSITIONS[mv["position"]]}' if mv["position"] else "")
    s = (f'<g class="hv" data-tag="{esc(mv["tag"])}"><title>{esc(title)}</title>'
         f'<g transform="translate({x:.2f},{y:.2f}) rotate({mv["rot"]:g}) scale({mv["scale"]:g})">'
         f'{valve_body(mv["cls"], is_closed(mv))}</g>')
    lx, ly, la = mv["label_pos"]
    s += f'<text x="{lx:.2f}" y="{ly:.2f}" class="hvl {la}">{esc(mv["label"])}</text>'
    if mv["position"] in ("LO", "LC"):
        mx, my, ma = mv["mark_pos"]
        s += f'<text x="{mx:.2f}" y="{my:.2f}" class="hvl {ma}">{mv["position"]}</text>'
    return s + "</g>"


def end_fitting(kind, x, y):
    """Open end of a vent (VentLine, pipe end at the top) or drain (Funnel below the pipe end)."""
    if kind == "Funnel":
        return f'<path d="M{x - 1.6:.2f},{y + 0.5:.2f} L{x:.2f},{y + 2.4:.2f} L{x + 1.6:.2f},{y + 0.5:.2f}" class="thin"/>'
    return f'<path d="M{x:.2f},{y:.2f} A0.8,0.8 0 0 1 {x + 1.6:.2f},{y:.2f} V{y + 1.0:.2f}" class="br"/>'


def branch(br):
    (x0, y0), (x1, y1) = br["pts"]
    return (f'<path d="M{x0:.2f},{y0:.2f} L{x1:.2f},{y1:.2f}" class="br"/>' + manual_valve(br["valve"])
            + end_fitting(br["end"]["kind"], br["end"]["x"], br["end"]["y"]))


def legs(pts):
    out, s = [], 0.0
    for a, b in zip(pts, pts[1:]):
        n = math.dist(a, b)
        out.append((a, b, s, n))
        s += n
    return out


def length(pts):
    return sum(math.dist(a, b) for a, b in zip(pts, pts[1:]))


def point_at(pts, s):
    """Point and direction (degrees, clockwise with y down) at arc length s along pts."""
    lg = legs(pts)
    for a, b, s0, n in lg:
        if s <= s0 + n + 1e-9 or (a, b) == lg[-1][:2]:
            t = (s - s0) / n if n else 0.0
            return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t), math.degrees(math.atan2(b[1] - a[1], b[0] - a[0]))


def along(pts, p):
    """Arc length of the point on pts nearest to p."""
    best = None
    for a, b, s0, n in legs(pts):
        dx, dy = b[0] - a[0], b[1] - a[1]
        t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / max(dx * dx + dy * dy, 1e-12)))
        d = math.dist(p, (a[0] + dx * t, a[1] + dy * t))
        if best is None or d < best[0] - 1e-9:
            best = (d, s0 + n * t)
    return best[1]


def cut(pts, s0, s1):
    """The part of pts from arc length s0 to s1, with the bends in between."""
    out = [point_at(pts, s0)[0]]
    for a, b, st, n in legs(pts)[:-1]:
        if s0 + 1e-6 < st + n < s1 - 1e-6:
            out.append(b)
    out.append(point_at(pts, s1)[0])
    return out


def place(pts, halves, from_end=False, start=4.0, clear=2.0):
    """Arc lengths along pts for items with the given half pitches, in order from the start (or the end),
    each on a straight leg and clear of the bends."""
    work = pts[::-1] if from_end else list(pts)
    lg, total = legs(work), length(work)
    out, cursor = [], start
    for h in halves:
        c = cursor + h
        while True:
            leg = next((g for g in lg if g[2] - 1e-9 <= c <= g[2] + g[3] + 1e-9), None)
            if leg is None:
                raise ValueError(f"no room for {len(halves)} valves on the line {pts}")
            if abs(leg[0][1] - leg[1][1]) > 1e-6:
                # manual valves go on horizontal stretches, where their tags have room
                nxt = lg.index(leg) + 1
                if nxt >= len(lg):
                    raise ValueError(f"no room for {len(halves)} valves on the line {pts}")
                c = lg[nxt][2] + clear + h
                continue
            lo = leg[2] + (clear if leg[2] > 0 else 0)
            hi = leg[2] + leg[3] - (clear if leg[2] + leg[3] < total - 1e-9 else start)
            if c - h >= lo - 1e-9 and c + h <= hi + 1e-9:
                break
            if c - h < lo:
                c = lo + h
                continue
            nxt = lg.index(leg) + 1
            if nxt >= len(lg):
                raise ValueError(f"no room for {len(halves)} valves on the line {pts}")
            c = lg[nxt][2] + clear + h
        out.append(total - c if from_end else c)
        cursor = c + h
    return out


def piping_specs(eq, key):
    """Validated valve specs of an equipment's piping section (detailed units only)."""
    items = (eq.piping or {}).get(key) or []
    if isinstance(items, dict):
        items = [dict(items, type=key)]
    for it in items:
        if it.get("type") not in PIPING_TYPES:
            raise ValueError(f"{eq.id} piping {key}: type must be one of {', '.join(sorted(PIPING_TYPES))}")
        if "valve" not in it:
            raise ValueError(f"{eq.id} piping {key}: valve class missing")
        pos = it.get("position")
        if it["valve"].endswith("CheckValve"):
            if pos:
                raise ValueError(f"{eq.id} piping {key}: a check valve has no normal position")
        elif pos not in POSITIONS:
            hint = " (quote it in YAML: a bare NO reads as false)" if isinstance(pos, bool) else ""
            raise ValueError(f"{eq.id} piping {key}: position must be one of {', '.join(POSITIONS)}, "
                             f"not {pos!r}{hint}")
    return items


def neighbours(area, unit):
    """Previous and next unit on the process line of an area (units with no in-line equipment are skipped)."""
    line = [u for u in area.units if any(e.template not in NOT_IN_LINE for e in u.equipment)]
    if unit not in line:
        return None, None
    i = line.index(unit)
    return (line[i - 1] if i > 0 else None), (line[i + 1] if i + 1 < len(line) else None)


def unit_sheet(plant, area, unit, unit_code, dwg, dwg_of_unit, prev_unit, next_unit, sheet, sheets, today):
    eqs = sorted(unit.equipment, key=lambda e: (FLOW_RANK.get(e.template, 99), e.id))
    n = len(eqs)
    cols = min(6, n)
    rows = math.ceil(n / cols)
    dx0, dy0, dx1, dy1 = DRAW
    cw, ch = (dx1 - dx0) / cols, (dy1 - dy0) / rows
    rng_seed = zlib.crc32(unit.path.encode())
    body, inline = [], []
    instruments = []
    # the same layout as plain data, for exporters (tools/dexpi_export.py); coordinates in mm, y down
    model = {"equipment": [], "instruments": [], "valves": [], "lines": []}
    code = LINE_CODE.get(area.id, "P")
    hv_seq = [0]
    extra_lines = []   # vent and drain branches from equipment nozzles

    def manual(spec, eq, x, y, rot=0.0, small=False, label_pos=None, mark_pos=None):
        hv_seq[0] += 1
        num = f"{hv_seq[0]:03d}"
        sc = 0.75 if small else 1.0
        return {"kind": spec["type"], "x": x, "y": y, "rot": rot, "scale": sc, "h": 2.2 * sc, "cls": spec["valve"],
                "position": spec.get("position"), "label": f"HV {num}", "tag": f"{unit_code}-HV{num}", "eq": eq,
                "label_pos": label_pos or (x, y + 3.9, "mid"), "mark_pos": mark_pos or (x, y - 2.3, "mid")}

    def tee(spec, eq, x, y):
        """A vent (up) or drain (down) branch from a horizontal line at (x, y)."""
        up = spec["type"] == "vent"
        d = -1 if up else 1
        vy, ey = y + d * 5, y + d * 10
        mv = manual(spec, eq, x, vy, rot=-90 if up else 90, small=True,
                    label_pos=(x, ey - 2.2, "mid") if up else (x, ey + 5.0, "mid"),
                    mark_pos=(x + 1.8, vy + 0.6, "start"))
        br = {"pts": [(x, y), (x, ey)], "valve": mv, "size": BRANCH_SIZE,
              "end": {"kind": "VentLine" if up else "Funnel", "x": x, "y": ey}}
        return {"kind": "tee", "x": x, "y": y, "h": 0.0, "branch": br, "eq": eq}

    def inline_item(spec, eq, pts, at):
        (x, y), ang = point_at(pts, at)
        horizontal = abs(math.sin(math.radians(ang))) < 1e-6
        if spec["type"] in ("vent", "drain"):
            if not horizontal:
                raise ValueError(f"{eq.id}: vent and drain branches need a horizontal stretch of line")
            return tee(spec, eq, x, y)
        if horizontal:
            return manual(spec, eq, x, y, rot=round(ang % 360, 3))
        return manual(spec, eq, x, y, rot=round(ang % 360, 3), label_pos=(x - 2.6, y + 0.6, "end"),
                      mark_pos=(x + 2.6, y + 0.6, "start"))

    def line_items(src, dst, pts):
        """Manual valves and branches placed on a line: after the source's control valves, before the target."""
        items = []
        specs = piping_specs(src, "downstream") if src is not None else []
        if specs:
            for spec, at in zip(specs, place(pts, [HALF[x["type"]] for x in specs], start=3.0)):
                items.append(inline_item(spec, src, pts, at))
        specs = piping_specs(dst, "inlet") if dst is not None else []
        if specs:
            back = list(reversed(specs))
            placed = list(zip(back, place(pts, [HALF[x["type"]] for x in back], from_end=True)))
            for spec, at in reversed(placed):
                items.append(inline_item(spec, dst, pts, at))
        return items

    def draw_item(it):
        return branch(it["branch"]) if it["kind"] == "tee" else manual_valve(it)
    for k, eq in enumerate(eqs):
        r, c = divmod(k, cols)
        cx = dx0 + cw * (c + 0.5)
        top = dy0 + ch * r
        cy = top + 10 + (ch - 10) / 2
        svg, (bx0, by0, bx1, by1), inlet, outlet = SYMBOLS[eq.template]()
        g = [f'<g transform="translate({cx:.2f},{cy:.2f})">{svg}</g>',
             f'<text x="{cx:.2f}" y="{top + 4.5:.2f}" class="eqtag">{esc(eq.id)}</text>',
             f'<text x="{cx:.2f}" y="{top + 7.8:.2f}" class="eqname">{esc(eq.name.upper())}</text>']
        ins = instruments_of(eq)
        instruments.extend(ins)
        # valve position transmitters sit next to their control valve, the rest around the equipment
        tracking = [i for i in ins if i.pv.params.get("tracks")]
        tracked_by = {i.pv.params["tracks"]: i for i in tracking}
        rows = [i for i in ins if i not in tracking]
        rec = {"eq": eq, "x": cx, "y": cy, "top": top, "bbox": (cx + bx0, cy + by0, cx + bx1, cy + by1),
               "inlet": (cx + inlet[0], cy + inlet[1]) if inlet else None,
               "outlet": (cx + outlet[0], cy + outlet[1]) if outlet else None, "valves": [], "items": [],
               "extra_nozzles": []}
        model["equipment"].append(rec)
        # bubbles in rows of three: above, below, above, below
        valves = []
        for j, i in enumerate(rows):
            row, pos = divmod(j, 3)
            above = row % 2 == 0
            tier = row // 2
            # outer tiers sit between the bubbles below them, so their leaders pass in the gaps
            xo = (-13, 0, 13)[pos] if tier == 0 else (-6.5, 6.5, -19.5)[pos]
            bx = cx + xo
            lift = 4 if eq.template == "pump" else 0
            if above:
                by = cy + by0 - 8 - lift - 12 * tier
                ex, ey = min(max(bx, cx + bx0), cx + bx1), cy + by0
                leader = [(bx, by + 4.5), (ex, ey)]
            else:
                by = cy + by1 + 8 + 12 * tier
                ex, ey = min(max(bx, cx + bx0), cx + bx1), cy + by1
                leader = [(bx, by - 4.5), (ex, ey)]
            g.append(f'<path d="M{leader[0][0]:.2f},{leader[0][1]:.2f} L{ex:.2f},{ey:.2f}" class="thin"/>')
            irec = {"ins": i, "x": bx, "y": by, "eq": eq, "leader": leader, "signal": None}
            if i.kind == "loop" and i.letters in VALVE_LOOPS and outlet:
                valves.append((i, bx, by, above, irec))
            elif i.kind == "loop" and i.letters == "TIC" and eq.template == "furnace":
                # fuel gas valve on a line into the firebox
                fx, fy = cx - 13, cy + 11
                g.append(f'<path d="M{fx - 17:.2f},{fy:.2f} H{fx:.2f}" class="proc"/>' + arrow(fx, fy))
                g.append(f'<text x="{fx - 17:.2f}" y="{fy - 1:.2f}" class="note">FG</text>')
                cls, fail = valve_spec(i)
                g.append(valve(fx - 8, fy, f"TV {i.number}", fail))
                g.append(f'<path d="M{bx:.2f},{by:.2f} L{fx - 8:.2f},{fy - 6.5:.2f}" class="sig"/>')
                irec["signal"] = [(bx, by), (fx - 8, fy - 6.5)]
                v = {"ins": i, "x": fx - 8, "y": fy, "label": f"TV {i.number}", "eq": eq, "cls": cls, "fail": fail,
                     "kind": "control", "h": 2.5}
                model["valves"].append(v)
                model["lines"].append({"label": None, "fluid": "FG", "from": None, "to": eq,
                                       "pts": [(fx - 17, fy), (fx, fy)], "valves": [v], "offpage": None,
                                       "text": ("FG", fx - 17, fy - 1)})
            elif i.kind == "loop":
                g.append(f'<path d="M{bx:.2f},{by:.2f} L{cx:.2f},{cy:.2f}" class="sig"/>')
                irec["signal"] = [(bx, by), (cx, cy)]
            g.append(bubble(round(bx, 2), round(by, 2), i))
            model["instruments"].append(irec)
        stub_end = None
        if outlet:
            ox, oy = cx + outlet[0], cy + outlet[1]
            outlet_specs = piping_specs(eq, "outlet")
            if outlet_specs:
                # manual valves and branches first, then the control valves
                cursor, xs, vxs = ox + 0.5, [], []
                for spec in outlet_specs:
                    xs.append(cursor + HALF[spec["type"]])
                    cursor += 2 * HALF[spec["type"]]
                for _ in valves:
                    vxs.append(cursor + HALF["control"])
                    cursor += 2 * HALF["control"]
                length = cursor + 1 - ox
            else:
                length = 9 + 8 * max(len(valves) - 1, 0) if valves else 4
                vxs = [ox + 5 + 8 * v for v in range(len(valves))]
            stub_end = (ox + length, oy)
            g.append(f'<path d="M{ox:.2f},{oy:.2f} H{ox + length:.2f}" class="proc"/>')
            for spec, x in zip(outlet_specs, xs if outlet_specs else []):
                it = tee(spec, eq, x, oy) if spec["type"] in ("vent", "drain") else manual(spec, eq, x, oy)
                rec["items"].append(it)
                g.append(draw_item(it))
            for v, (i, bx, by, above, irec) in enumerate(valves):
                vx = vxs[v]
                cls, fail = valve_spec(i)
                zi = tracked_by.get(i.pv.params.get("key"))
                if zi:
                    # position transmitter below the valve; its connection passes behind the valve tag
                    zx, zy = vx, oy + 10 + 11 * tracking.index(zi)
                    g.append(f'<path d="M{zx:.2f},{zy - 4.5:.2f} V{oy + 1.8:.2f}" class="thin"/>')
                g.append(valve(vx, oy, f"{VALVE_LOOPS[i.letters]} {i.number}", fail, halo=bool(zi)))
                v = {"ins": i, "x": vx, "y": oy, "label": f"{VALVE_LOOPS[i.letters]} {i.number}", "eq": eq,
                     "cls": cls, "fail": fail, "kind": "control", "h": 2.5}
                if zi:
                    g.append(bubble(round(zx, 2), round(zy, 2), zi))
                    v["position_ins"] = zi
                    model["instruments"].append({"ins": zi, "x": zx, "y": zy, "eq": eq, "signal": None, "valve": v,
                                                 "leader": [(zx, zy - 4.5), (zx, oy + 1.8)]})
                model["valves"].append(v)
                rec["valves"].append(v)
                g.append(f'<path d="M{bx:.2f},{by + (4.5 if above else -4.5):.2f} L{vx:.2f},{oy - 6.5:.2f}" '
                         f'class="sig"/>')
                irec["signal"] = [(bx, by + (4.5 if above else -4.5)), (vx, oy - 6.5)]
        for i in tracking:
            if not any(r.get("valve") and r["ins"] is i for r in model["instruments"]):
                raise ValueError(f"{i.stem}: loop {i.pv.params['tracks']!r} has no control valve on the drawing")
        n_above = sum(1 for j in range(len(rows)) if (j // 3) % 2 == 0)
        for key in ("vent", "drain"):
            for spec in piping_specs(eq, key):
                up = key == "vent"
                crowded = n_above if up else len(rows) - n_above
                x = cx + (-6.5 if crowded else 0.0)
                y0 = cy + (by0 if up else by1)
                d = -1 if up else 1
                vy, ey = y0 + d * 5.5, y0 + d * 11
                mv = manual(spec, eq, x, vy, rot=-90 if up else 90, small=True,
                            label_pos=(x, ey - 2.2, "mid") if up else (x, ey + 5.0, "mid"),
                            mark_pos=(x + 1.8, vy + 0.6, "start"))
                end = {"kind": "VentLine" if up else "Funnel", "x": x, "y": ey}
                g.append(branch({"pts": [(x, y0), (x, ey)], "valve": mv, "end": end}))
                nz = "N4" if up else "N5"
                rec["extra_nozzles"].append((nz, (x, y0)))
                extra_lines.append({"label": None, "label_pos": None, "fluid": code, "from": eq, "from_nozzle": nz,
                                    "to": None, "pts": [(x, y0), (x, ey)], "valves": [mv], "offpage": None,
                                    "end": end, "size": BRANCH_SIZE})
        body.append("".join(g))
        if eq.template not in NOT_IN_LINE:
            inline.append((eq, (cx + inlet[0], cy + inlet[1]), stub_end, r))

    # process lines between equipment, numbered per unit
    seq = 1
    sizes = [PIPE_SIZES[(rng_seed >> (2 * i)) % len(PIPE_SIZES)] for i in range(len(inline) + 1)]

    def line_label(x0, x1, y, i, items=()):
        nonlocal seq
        label = f'{sizes[i]}-{code}-{unit_code}{seq:03d}'
        seq += 1
        pos = None
        blocked = sorted((it["x"] - HALF.get(it["kind"], 1.5) - 0.8, it["x"] + HALF.get(it["kind"], 1.5) + 0.8)
                         for it in items if abs(it["y"] - y) < 0.01)
        if not unit.detailed:
            if abs(x1 - x0) > 16:
                pos = ((x0 + x1) / 2, y - 1.2)
        else:
            # the first free stretch beside the valves, else above them
            a0, a1 = min(x0, x1), max(x0, x1)
            need = 0.95 * len(label) + 1
            free, cur = [], a0
            for b0, b1 in blocked:
                if b0 > cur:
                    free.append((cur, min(b0, a1)))
                cur = max(cur, b1)
            free.append((cur, a1))
            # 2.5 mm clear of whatever ends the stretch on the left (a valve's fail action, a tag)
            fit = [f for f in free if f[1] - f[0] >= need + 2.5]
            if fit:
                pos = (fit[0][0] + 2.5 + need / 2, y - 1.2)
            elif a1 - a0 >= need:
                pos = ((a0 + a1) / 2, y - 4.6)
        if pos:
            body.append(f'<text x="{pos[0]:.2f}" y="{pos[1]:.2f}" class="line mid">{esc(label)}</text>')
        return label, pos

    for k in range(len(inline) - 1):
        eq, _, (sx, sy), row = inline[k]
        dst, (ix, iy), _, nrow = inline[k + 1]
        if row == nrow:
            # room for the target's inlet valves before the last bend
            mx = ix - (12 if piping_specs(dst, "inlet") else 4)
            if abs(sy - iy) > 0.01:
                pts, leg = [(sx, sy), (mx, sy), (mx, iy), (ix, iy)], (sx, mx, sy)
            else:
                pts, leg = [(sx, sy), (ix, iy)], (sx, ix if unit.detailed else mx, sy)
        else:
            gap = dy0 + ch * nrow - 1
            rx = max(dx1 - 2, sx + 2)
            pts = [(sx, sy), (rx, sy), (rx, gap), (dx0 + 2, gap), (dx0 + 2, iy), (ix, iy)]
            leg = (dx0 + 2, dx1 - 2, gap)
        items = line_items(eq, dst, pts)
        label, label_pos = line_label(*leg, k, items)
        body.append(polyline(pts))
        body.extend(draw_item(it) for it in items)
        src_rec = next(r for r in model["equipment"] if r["eq"] is eq)
        model["lines"].append({"label": label, "label_pos": label_pos, "fluid": code, "from": eq,
                               "to": dst, "pts": [src_rec["outlet"]] + pts,
                               "valves": src_rec["items"] + src_rec["valves"] + items, "offpage": None})
    if inline:
        first_eq, (ix, iy), _, _ = inline[0]
        src = f"FROM {dwg_of_unit[prev_unit.path]}\n{prev_unit.id}" if prev_unit else "FROM\nBATTERY LIMIT"
        body.append(offpage(dx0 - 3, iy, src, "in"))
        body.append(polyline([(dx0 + 23, iy), (ix, iy)]))
        items = line_items(None, first_eq, [(dx0 + 23, iy), (ix, iy)])
        body.extend(draw_item(it) for it in items)
        model["lines"].insert(0, {"label": None, "fluid": code, "from": None, "to": first_eq,
                                  "pts": [(dx0 + 23, iy), (ix, iy)], "valves": items,
                                  "offpage": {"side": "in", "text": src, "x": dx0 - 3, "y": iy,
                                              "drawing": dwg_of_unit[prev_unit.path] if prev_unit else None}})
        last_eq, _, (sx, sy), last_row = inline[-1]
        dst = f"TO {dwg_of_unit[next_unit.path]}\n{next_unit.id}" if next_unit else "TO\nBATTERY LIMIT"
        last_rec = next(r for r in model["equipment"] if r["eq"] is last_eq)
        if eqs.index(last_eq) < len(eqs) - 1 and (len(eqs) - 1) // cols == last_row:
            # equipment off the process line sits further along this row: pass below it
            lane = dy0 + ch * (last_row + 1) - 4
            drop = dx0 + cw * (eqs.index(last_eq) % cols + 1) - 3   # cell edge, clear of the bubbles
            out_pts = [(sx, sy), (drop, sy), (drop, lane), (dx1 - 23, lane)]
        else:
            out_pts = [(sx, sy), (dx1 - 23, sy)]
        body.append(polyline(out_pts))
        items = line_items(last_eq, None, out_pts)
        body.extend(draw_item(it) for it in items)
        body.append(offpage(dx1 + 3, out_pts[-1][1], dst, "out"))
        model["lines"].append({"label": None, "fluid": code, "from": last_eq, "to": None,
                               "pts": [last_rec["outlet"]] + out_pts,
                               "valves": last_rec["items"] + last_rec["valves"] + items,
                               "offpage": {"side": "out", "text": dst, "x": dx1 + 3, "y": out_pts[-1][1],
                                           "drawing": dwg_of_unit[next_unit.path] if next_unit else None}})

    model["lines"].extend(extra_lines)
    for ln in model["lines"]:
        # items in flow order, with their arc length along the line
        for it in ln["valves"]:
            it["s"] = along(ln["pts"], (it["x"], it["y"]))
        ln["valves"] = sorted(ln["valves"], key=lambda it: it["s"])

    notes = [
        "NOTES",
        f"1. INSTRUMENT NUMBERS ARE PREFIXED WITH THE UNIT NUMBER: TI 012 ON THIS SHEET IS TAG {unit_code}-TI012.",
        "2. ALL INSTRUMENTS ARE WIRED TO THE DCS. CONTROL LOOPS PUBLISH _PV, _SP AND _OP, OTHER INSTRUMENTS _PV,",
        "    CALCULATED VALUES _CV AND LAB RESULTS _LV.",
        f"3. OPC UA NODEID: ns={NS};s=NVR.{area.id}.{unit.id}.<EQUIPMENT>.<TAG>_<SIGNAL>, E.G.",
        f"    ns={NS};s={instruments[0].pv.path}." if instruments else "",
        "4. RANGES, NORMAL VALUES AND ALARM LIMITS: SEE INSTRUMENT INDEX NVR-INX-001.",
        "5. SYMBOLS: SEE LEGEND NVR-PID-001.",
    ]
    nt = "".join(f'<text x="13" y="{251 + 4 * i}" class="notes{" eqtag" if i == 0 else ""}"'
                 f'{" style=\"text-anchor:start\"" if i == 0 else ""}>{esc(s)}</text>' for i, s in enumerate(notes))
    body.append(nt)
    model["notes"], model["notes_svg"] = notes, nt
    model["frame"] = frame(dwg, "PIPING & INSTRUMENTATION DIAGRAM", f"{area.id} {area.name.upper()} - {unit.id} "
                           f"{unit.name.upper()}", sheet, sheets, today)
    body.append(model["frame"])
    return svg_doc("".join(body)), instruments, model


def legend_sheet(sheet, sheets, today):
    body = ['<text x="20" y="25" class="h2" style="font-weight:bold">EQUIPMENT</text>']
    names = [("pump", "CENTRIFUGAL PUMP (P)"), ("compressor", "CENTRIFUGAL COMPRESSOR, MOTOR DRIVEN (K)"),
             ("column", "DISTILLATION COLUMN (C)"), ("exchanger", "SHELL AND TUBE EXCHANGER (E)"),
             ("furnace", "FIRED HEATER (H)"), ("drum", "SEPARATOR DRUM (V)"), ("reactor", "FIXED BED REACTOR (R)"),
             ("tank", "STORAGE TANK, CONE ROOF (T)"), ("stream", "PRODUCT SAMPLE POINT (S)"),
             ("analyzer", "STACK WITH EMISSIONS ANALYZER (Q)"), ("generator", "GAS TURBINE GENERATOR (G)")]
    for k, (name, text) in enumerate(names):
        col, row = divmod(k, 6)
        x, y = 40 + col * 125, 48 + row * 32
        svg = SYMBOLS[name]()[0].replace('id="bed"', f'id="bed-l{k}"').replace("url(#bed)", f"url(#bed-l{k})")
        body.append(f'<g transform="translate({x},{y}) scale(0.55)">{svg}</g>')
        body.append(f'<text x="{x + 22}" y="{y + 1}" class="tbl">{esc(text)}</text>')
    x0 = 290
    body.append(f'<text x="{x0}" y="25" class="h2" style="font-weight:bold">INSTRUMENTS</text>')

    class Fake:
        def __init__(self, kind, letters):
            self.kind, self.letters, self.number, self.stem = kind, letters, "012", f"11-{letters}012"
            self.pv = type("T", (), {"desc": ""})()

    items = [("loop", "FIC", "CONTROL LOOP IN DCS (PV, SP, OP)"), ("pv", "PT", "MEASUREMENT INDICATED IN DCS (PV)"),
             ("status", "XS", "EQUIPMENT STATUS (RUNNING / BREAKER)"), ("cv", "UI", "CALCULATED VALUE IN DCS (CV)"),
             ("lv", "AI", "LABORATORY RESULT (LV)")]
    for k, (kind, letters, text) in enumerate(items):
        y = 42 + k * 14
        body.append(bubble(x0 + 6, y, Fake(kind, letters)))
        body.append(f'<text x="{x0 + 16}" y="{y + 1}" class="tbl">{esc(text)}</text>')
    y = 42 + len(items) * 14
    body.append(valve(x0 + 6, y + 3, "FV 012", "FC"))
    body.append(f'<path d="M{x0},{y + 3} H{x0 + 12}" class="proc"/>')
    body.append(f'<text x="{x0 + 16}" y="{y + 4}" class="tbl">CONTROL VALVE (FV, LV, PV, TV)</text>')
    body.append(f'<text x="{x0 + 16}" y="{y + 8}" class="tbl">FAIL ACTION: '
                f'{esc(", ".join(f"{k} {v}" for k, v in FAIL_ACTIONS.items()))}</text>')
    y += 14
    body.append(f'<path d="M{x0},{y} H{x0 + 12}" class="proc"/>' + arrow(x0 + 12, y))
    body.append(f'<text x="{x0 + 16}" y="{y + 1}" class="tbl">PROCESS LINE WITH FLOW DIRECTION</text>')
    y += 10
    body.append(f'<path d="M{x0},{y} H{x0 + 12}" class="sig"/>')
    body.append(f'<text x="{x0 + 16}" y="{y + 1}" class="tbl">ELECTRICAL SIGNAL</text>')
    y += 10
    body.append(f'<path d="M{x0},{y} H{x0 + 12}" class="thin"/>')
    body.append(f'<text x="{x0 + 16}" y="{y + 1}" class="tbl">INSTRUMENT PROCESS CONNECTION</text>')
    y += 12
    body.append(offpage(x0 - 2, y, "TO NVR-PID-12-01\nU12", "in"))
    body.append(f'<text x="{x0 + 30}" y="{y + 1}" class="tbl">OFF-PAGE CONNECTOR</text>')

    letters = [("A", "ANALYSIS"), ("D", "DENSITY"), ("E", "VOLTAGE"), ("F", "FLOW"), ("I", "CURRENT / INDICATE"), ("J", "POWER"), ("L", "LEVEL"), ("P", "PRESSURE"), ("PD", "DIFFERENTIAL PRESSURE"),
               ("Q", "QUANTITY / HEAT DUTY"), ("S", "SPEED / FREQUENCY"), ("T", "TEMPERATURE"),
               ("TD", "TEMPERATURE DIFFERENCE"), ("U", "MULTIVARIABLE"), ("V", "VIBRATION"), ("W", "WEIGHT / INVENTORY"),
               ("X", "STATUS (XS)"), ("C", "CONTROL (SUCCEEDING)"), ("R", "RATIO (PRI)"), ("T", "TRANSMITTER (SUCCEEDING)")]
    y0 = 192
    body.append(f'<text x="{x0}" y="{y0}" class="h2" style="font-weight:bold">ISA 5.1 LETTERS</text>')
    for k, (l, t) in enumerate(letters):
        col, row = divmod(k, 10)
        tx, ty = x0 + col * 58, y0 + 7 + row * 4.4
        body.append(f'<text x="{tx}" y="{ty}" class="tbl" style="font-weight:bold">{l}</text>'
                    f'<text x="{tx + 7}" y="{ty}" class="tbl">{esc(t)}</text>')
    # manual valves, vents and drains (detailed sheets)
    px, py = 150, 190
    body.append(f'<text x="{px}" y="{py}" class="h2" style="font-weight:bold">PIPING (DETAILED SHEETS)</text>')

    def hv(cls, position=None, rot=0, scale=1.0, x=px + 6, y=0.0):
        return {"x": x, "y": y, "rot": rot, "scale": scale, "cls": cls, "position": position, "tag": "", "label": "",
                "label_pos": (x, y, "mid"), "mark_pos": (x, y - 2.3, "mid")}

    rows = [("GateValve", None, "GATE VALVE, NORMALLY OPEN (HV 001: TAG 11-HV001)"),
            ("GateValve", "NC", "NORMALLY CLOSED VALVE IS DRAWN FILLED"),
            ("BallValve", None, "BALL VALVE"),
            ("GateValve", "LO", "LO / LC: LOCKED OPEN / LOCKED CLOSED"),
            ("SwingCheckValve", None, "CHECK VALVE, FLOW LEFT TO RIGHT")]
    for k, (cls, pos, text) in enumerate(rows):
        y = py + 8 + 7 * k
        body.append(f'<path d="M{px},{y} H{px + 12}" class="proc"/>')
        body.append(manual_valve(hv(cls, pos, y=y)))
        body.append(f'<text x="{px + 16}" y="{y + 1}" class="tbl">{esc(text)}</text>')
    y = py + 8 + 7 * len(rows) + 1
    for k, (end, text) in enumerate((("VentLine", "VENT: BRANCH WITH VALVE, OPEN TO ATMOSPHERE"),
                                     ("Funnel", "DRAIN: BRANCH WITH VALVE TO A DRAIN FUNNEL"))):
        x = px + 3 + 8 * k
        up = end == "VentLine"
        y0, ey = (y + 4, y - 4) if up else (y - 4, y + 3)
        body.append(branch({"pts": [(x, y0), (x, ey)], "end": {"kind": end, "x": x, "y": ey},
                            "valve": hv("BallValve", "NC", rot=-90 if up else 90, scale=0.75, x=x, y=(y0 + ey) / 2)}))
    body.append(f'<text x="{px + 16}" y="{y - 1}" class="tbl">VENT (LEFT) AND DRAIN (RIGHT) BRANCHES</text>')
    body.append(f'<text x="{px + 16}" y="{y + 3}" class="tbl">ZI: VALVE POSITION, BELOW ITS CONTROL VALVE</text>')
    body.append(frame("NVR-PID-001", "LEGEND AND SYMBOLS", "PIPING & INSTRUMENTATION DIAGRAMS", sheet, sheets, today))
    return svg_doc("".join(body))


def cover_sheet(drawings, sheets, today, train_note):
    body = ['<text x="20" y="40" class="h1">NORDVIK REFINERY (NVR)</text>',
            '<text x="20" y="50" class="h2">PIPING &amp; INSTRUMENTATION DIAGRAMS - DRAWING LIST</text>',
            f'<text x="20" y="57" class="tbl">{esc(train_note)}</text>',
            '<text x="20" y="62" class="tbl">FICTIONAL PLANT, GENERATED FROM THE OPC UA SIMULATOR MODEL '
            '(simulator/plant.yaml). FOR SOFTWARE TESTING ONLY.</text>']
    y = 75
    body.append(f'<path d="M20,{y - 4} H300" class="thin"/>')
    for x, t in ((20, "DRAWING NO."), (70, "TITLE"), (230, "REV"), (250, "SHEET")):
        body.append(f'<text x="{x}" y="{y}" class="tbl" style="font-weight:bold">{t}</text>')
    body.append(f'<path d="M20,{y + 1.5} H300" class="thin"/>')
    for k, (dwg, title, sheet) in enumerate(drawings):
        yy = y + 6 + k * 5.6
        body.append(f'<text x="20" y="{yy}" class="tbl">{esc(dwg)}</text><text x="70" y="{yy}" class="tbl">'
                    f'{esc(title)}</text><text x="230" y="{yy}" class="tbl">{REV}</text>'
                    f'<text x="250" y="{yy}" class="tbl">{esc(sheet)}</text>')
    body.append(frame("NVR-PID-000", "DRAWING LIST", "PIPING & INSTRUMENTATION DIAGRAMS", 1, sheets, today))
    return svg_doc("".join(body))


# ---------------------------------------------------------------------------------------------- index

def index_rows(plant, dwg_of_unit):
    rows = []
    for area in plant.areas:
        for unit in area.units:
            for eq in unit.equipment:
                for ins in instruments_of(eq):
                    pv = ins.pv
                    lim = {2: "", 1: "", -1: "", -2: ""}
                    if ins.kind in ("pv", "loop") and not pv.params.get("tracks"):
                        lv = limit_levels([pv.base], [pv.lo], [pv.hi])
                        lim = {k: fmt(float(v[0])) for k, v in lv.items()}
                    normal = "" if ins.kind in ("cv", "status") else fmt(pv.base)
                    rng = "0 / 1" if pv.vtype == "Boolean" else f"{fmt(pv.lo)} - {fmt(pv.hi)}"
                    rows.append({
                        "tag": ins.stem, "service": pv.desc, "type": KIND_TEXT[ins.kind], "signals": ins.signals,
                        "equipment": eq.id, "area": area.id, "unit": unit.id, "range": rng, "eu": pv.eu,
                        "normal": normal, "LL": lim[-2], "L": lim[-1], "H": lim[1], "HH": lim[2],
                        "rate": pv.rate, "pid": dwg_of_unit[unit.path],
                        "nodeid": f"ns={NS};s={pv.path}",
                        "unit_title": f"{area.id} {area.name} / {unit.id} {unit.name}",
                    })
    return rows


INDEX_COLS = [("tag", "Tag"), ("service", "Service"), ("type", "Type"), ("signals", "Signals"),
              ("equipment", "Equipment"), ("range", "Range"), ("eu", "Unit"), ("normal", "Normal"),
              ("LL", "LL"), ("L", "L"), ("H", "H"), ("HH", "HH"), ("pid", "P&ID"), ("nodeid", "OPC UA NodeId (first signal)")]


def index_html(rows, today):
    out = ['<section class="index"><div class="ihead"><b>NORDVIK REFINERY (NVR) - INSTRUMENT INDEX</b>'
           f'<span>NVR-INX-001 rev {REV} - issued {today} - fictional plant, for software testing only</span></div>',
           '<p class="inote">Alarm limits apply to the first signal (_PV). An empty limit is not configured. '
           'Normal = normal operating value; for control loops this is the setpoint.</p>']
    current = None
    for r in rows:
        if r["unit_title"] != current:
            if current is not None:
                out.append("</tbody></table>")
            current = r["unit_title"]
            out.append(f'<h3>{esc(current)} <span>- {esc(r["pid"])}</span></h3><table><thead><tr>'
                       + "".join(f"<th>{esc(h)}</th>" for _, h in INDEX_COLS) + "</tr></thead><tbody>")
        out.append("<tr>" + "".join(f"<td>{esc(r[k])}</td>" for k, _ in INDEX_COLS) + "</tr>")
    out.append("</tbody></table></section>")
    return "".join(out)


PAGE_CSS = """
@page { size: 420mm 297mm; margin: 0 }
html, body { margin: 0; padding: 0; background: #fff; color: #000; font-family: Arial, Helvetica, sans-serif }
.page { width: 420mm; height: 297mm; page-break-after: always; break-after: page; overflow: hidden }
.page svg { display: block }
.index { padding: 12mm 14mm; font-size: 7.5pt }
.ihead { display: flex; justify-content: space-between; border-bottom: 0.4mm solid #000; padding-bottom: 2mm;
         font-size: 10pt }
.inote { margin: 2mm 0 4mm }
.index h3 { font-size: 9pt; margin: 5mm 0 1.5mm; break-after: avoid }
.index h3 span { font-weight: normal }
.index table { width: 100%; border-collapse: collapse }
.index th, .index td { border: 0.2mm solid #999; padding: 0.6mm 1.2mm; text-align: left; vertical-align: top }
.index th { background: #eee }
.index tr { break-inside: avoid }
.index thead { display: table-header-group }
@media screen { body { background: #888 } .page, .index { background: #fff; margin: 8mm auto;
  box-shadow: 0 1mm 4mm rgba(0,0,0,.4) } .index { width: 392mm } }
"""


def find_browser():
    for p in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Google\Chrome\Application\chrome.exe"):
        if Path(p).exists():
            return p
    for name in ("msedge", "google-chrome", "chromium", "chromium-browser", "chrome"):
        p = shutil.which(name)
        if p:
            return p
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--seed", type=int, default=42, help="must match the server's --seed")
    ap.add_argument("--out", default=str(ROOT / "docs" / "pid"))
    ap.add_argument("--date", default=date.today().isoformat(), help="issue date on the drawings")
    ap.add_argument("--no-pdf", action="store_true", help="skip printing the PDF")
    args = ap.parse_args()

    plant = load_plant(args.config, trains=1, seed=args.seed)
    out = Path(args.out)
    (out / "sheets").mkdir(parents=True, exist_ok=True)
    units = [(a, u) for a in plant.areas for u in a.units]
    dwg_of_unit = {u.path: f"NVR-PID-{u.id[1:]}-01" for _, u in units}
    sheets = 2 + len(units) + 1   # cover, legend, units, index
    drawings = [("NVR-PID-000", "DRAWING LIST", "1"), ("NVR-PID-001", "LEGEND AND SYMBOLS", "2")]
    drawings += [(dwg_of_unit[u.path], f"{a.id} {a.name.upper()} - {u.id} {u.name.upper()}", str(3 + k))
                 for k, (a, u) in enumerate(units)]
    drawings.append(("NVR-INX-001", "INSTRUMENT INDEX", f"{sheets}"))

    pages = [("NVR-PID-000", cover_sheet(drawings, sheets, args.date, "ONE PROCESS TRAIN (SERVER --trains 1)")),
             ("NVR-PID-001", legend_sheet(2, sheets, args.date))]
    for k, (area, unit) in enumerate(units):
        # process units are fed by the previous unit of the same area
        prev_u, next_u = neighbours(area, unit)
        svg, _, _ = unit_sheet(plant, area, unit, unit.id[1:], dwg_of_unit[unit.path], dwg_of_unit,
                            prev_u, next_u, 3 + k, sheets, args.date)
        pages.append((dwg_of_unit[unit.path], svg))

    for name, svg in pages:
        ET.fromstring(svg)  # every sheet must be valid XML, or viewers show nothing
        (out / "sheets" / f"{name}.svg").write_text('<?xml version="1.0" encoding="UTF-8"?>\n' + svg,
                                                    encoding="utf-8")
    rows = index_rows(plant, dwg_of_unit)
    with open(out / "instrument-index.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=[k for k in rows[0] if k != "unit_title"], extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)

    doc = ['<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>NVR P&amp;ID set</title>'
           f'<meta name="viewport" content="width=device-width, initial-scale=1"><style>{PAGE_CSS}</style></head><body>']
    doc += [f'<div class="page" id="{name}">{svg}</div>' for name, svg in pages]
    doc.append(index_html(rows, args.date))
    doc.append("</body></html>")
    html_path = out / "NVR-PID.html"
    html_path.write_text("".join(doc), encoding="utf-8")
    print(f"Wrote {len(pages)} drawings, {len(rows)} instruments to {out}")

    if not args.no_pdf:
        browser = find_browser()
        if not browser:
            print("No Edge or Chrome found, skipped the PDF (open NVR-PID.html and print to PDF instead)")
            return
        pdf = out / "NVR-PID.pdf"
        subprocess.run([browser, "--headless", "--disable-gpu", "--no-pdf-header-footer",
                        f"--print-to-pdf={pdf}", html_path.resolve().as_uri()],
                       check=True, capture_output=True, timeout=180)
        print(f"Wrote {pdf}")


if __name__ == "__main__":
    main()
