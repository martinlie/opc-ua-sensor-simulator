"""Writes interlock (cause & effect) matrices for the detailed units, and synthetic control-system reports that
implement them with known differences, as test data for a historian's interlock import and validation.

For each detailed unit (plant.yaml: detailed: true), into docs/interlocks:

  NVR-IM-<unit>.json          the matrix in the historian's own format (varde-ic-matrix/1): functions, causes,
                              effects and links (cells)
  NVR-IM-<unit>.csv           the same matrix as a cause & effect grid, as a spreadsheet holds it
                              (varde-ic-matrix-csv/1): causes as rows, effects as columns, X in a cell
  NVR-REF-<unit>.csv          an Experion-style cross-module reference report: the signal connections from each
                              cause's alarm flag through a logic module to the effect's interlock pin
  NVR-PNT-<unit>.csv          an Experion-style point report: every point with its description, range, unit and
                              alarm trip points, the logic modules and their text comments
  NVR-IM-<unit>-planted.json  the differences planted between the matrix and the two reports, which a
                              validation must find (and nothing else)

and once for the plant:

  NVR-SD-levels.json          the shutdown levels and which level trips which (varde-shutdown-levels/1)

The interlocks come from the templates' interlocks sections in plant.yaml, the alarm limits from the same
formula the server's limit alarms use (simulator/alarms.py), and the targets (next pump, a loop's control valve)
from the P&ID layout (tools/pid_docs.py), so tags, limits and drawings agree.

The two reports are synthetic: their layout follows what an Experion export looks like (page header rows before
the column header, quoted fields, negative numbers written as ="-2.5", NAN for a limit not configured, NA for not
applicable, a byte order mark, CRLF line ends, UTF-8 with degree signs and Norwegian text), but block and pin
names are invented. The reference report lists each connection twice, once from each end. A link of the
separate safety system appears in the DCS only as the safety system's trip status, connected over ECI.
"""

import argparse
import csv
import io
import json
import math
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import yaml  # noqa: E402

import pid_docs as P  # noqa: E402
from simulator.alarms import limit_levels  # noqa: E402
from simulator.plant import DEFAULT_CONFIG, load_plant  # noqa: E402

LEVEL = {"HH": 2, "H": 1, "L": -1, "LL": -2}
FLAG = {"HH": "PVHHALM", "H": "PVHIALM", "L": "PVLOALM", "LL": "PVLLALM"}
VALVE_PREFIX = {"FIC": "FV", "LIC": "LV", "PIC": "PV", "TIC": "TV"}
SAFE_STATE = {"stop": "stopped", "close": "closed", "open": "open"}
ACTIONS = set(SAFE_STATE)
SYSTEMS = ("dcs", "dcs-safety", "sis")
COND_NO = {"HH": "høy-høy", "H": "høy", "L": "lav", "LL": "lav-lav", "stopped": "stopp"}
ACTION_NO = {"stop": "Stopp", "close": "Steng", "open": "Åpne"}
EU_TEXT = {"degC": "°C", "m3/h": "m³/h", "Nm3/h": "Nm³/h", "kg/m3": "kg/m³"}
SERVER = "NVR-EXP01"


def num(x):
    """A number as the matrix and the reports write it: at most 2 decimals, no trailing zeros."""
    s = f"{x:.2f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def stem(tag):
    return tag.name.rsplit("_", 1)[0]


# ---------------------------------------------------------------------------------------------- the matrix
class UnitMatrix:
    def __init__(self, plant, area, unit, cfg, dwg_of_unit):
        self.unit, self.area = unit, area
        self.code = unit.id[1:]
        self.dwg = dwg_of_unit[unit.path]
        self.defaults = cfg.get("interlock_defaults", {})
        self.levels = {lv["id"] for lv in cfg.get("shutdown_levels", [])}
        prev_u, next_u = P.neighbours(area, unit)
        _, _, model = P.unit_sheet(plant, area, unit, self.code, self.dwg, dwg_of_unit, prev_u, next_u, 1, 1,
                                   "2000-01-01")
        self.next, self.prev = {}, {}
        for ln in model["lines"]:
            if ln.get("from") is not None and ln.get("to") is not None:
                self.next[ln["from"].id] = ln["to"]
                self.prev[ln["to"].id] = ln["from"]
        self.functions, self.causes, self.effects, self.links = [], [], [], []
        self._effect_ids = {}
        for eq in unit.equipment:
            for spec in cfg["templates"][eq.template].get("interlocks") or []:
                self.add(eq, spec)

    def walk(self, eq, way, template):
        step = self.next if way == "next" else self.prev
        seen, at = set(), eq
        while at.id in step and at.id not in seen:
            seen.add(at.id)
            at = step[at.id]
            if at.template == template:
                return at
        raise ValueError(f"{eq.id}: no {template} {'downstream' if way == 'next' else 'upstream'} on the line")

    def target(self, eq, text):
        words = text.split()
        if words[:1] == ["self"]:
            te, rest = eq, words[1:]
        elif words[:1] in (["next"], ["previous"]) and len(words) >= 2:
            te, rest = self.walk(eq, words[0], words[1]), words[2:]
        elif words[:1] == ["valve"]:
            te, rest = eq, words
        else:
            raise ValueError(f"{eq.id}: unknown effect target {text!r}")
        if not rest:
            return {"tag": te.id, "kind": "equipment", "point": te.id, "block": "DEVCTLA", "eq": te}
        if len(rest) != 2 or rest[0] != "valve":
            raise ValueError(f"{eq.id}: unknown effect target {text!r}")
        loop = te.keys.get(rest[1])
        isa = loop.params.get("isa") if loop else None
        if isa not in VALVE_PREFIX or loop.kind != "pv" or rest[1] + "_op" not in te.keys:
            raise ValueError(f"{eq.id}: {rest[1]!r} is not a loop of {te.id} with a control valve")
        s = stem(loop)
        return {"tag": f"{self.code}-{VALVE_PREFIX[isa]}{s[-3:]}", "kind": "valve", "point": s, "block": "PIDA",
                "eq": te}

    def effect(self, tgt, action, sil):
        key = (tgt["tag"], action)
        if key not in self._effect_ids:
            d = self.defaults
            hours = d.get("sil_override_h", 0) if sil else d.get("override_h", 8)
            e = {"id": f"E{len(self.effects) + 1}", "tag": tgt["tag"], "action": action,
                 "safe_state": SAFE_STATE[action], "reset": d.get("reset", "manual"),
                 "override": {"allowed": hours > 0, "max_h": hours or None}}
            self.effects.append(e)
            self._effect_ids[key] = (e, tgt)
        return self._effect_ids[key][0]

    def add(self, eq, spec, extra_cause=None):
        n = len(self.functions) + 1
        fid = f"IF-{self.code}-{n:03d}"
        level, system, sil = spec["level"], spec.get("system", "dcs"), spec.get("sil")
        if level not in self.levels:
            raise ValueError(f"{eq.id}: unknown shutdown level {level!r}")
        if system not in SYSTEMS:
            raise ValueError(f"{eq.id}: system must be one of {', '.join(SYSTEMS)}")
        f = {"id": fid, "name": spec["name"].format(eq=eq.id), "level": level, "sil": sil,
             "sif": f"SIF-{self.code}-{n:03d}" if sil else None, "system": system, "hazop": None,
             "sheets": [self.dwg], "notes": ""}
        c = spec["cause"]
        d = self.defaults
        hours = d.get("sil_inhibit_h", 4) if sil else d.get("inhibit_h", 12)
        cause = {"id": f"C{len(self.causes) + 1}", "function": fid, "parameter": "PV", "condition": c["cond"],
                 "limit": None, "delay_s": c.get("delay", 0), "voting": d.get("voting", "1oo1"),
                 "inhibit": {"allowed": hours > 0, "max_h": hours or None}}
        if extra_cause:
            cause.update(extra_cause)
            point = None
        else:
            t = eq.keys.get(c["key"])
            if t is None:
                raise ValueError(f"{eq.id}: no tag {c['key']!r}")
            cause["tag"] = stem(t)
            if c["cond"] == "stopped":
                if t.kind != "status":
                    raise ValueError(f"{eq.id}: {c['key']} is not a status tag, it cannot be stopped")
            elif c["cond"] in LEVEL:
                v = float(limit_levels(t.base, t.lo, t.hi)[LEVEL[c["cond"]]])
                if math.isinf(v):
                    raise ValueError(f"{eq.id}: the {c['cond']} limit of {t.name} is beyond its range "
                                     "(disabled); pick another condition")
                cause["limit"] = {"value": float(num(v)), "unit": t.eu, "alarm": c["cond"]}
            else:
                raise ValueError(f"{eq.id}: unknown condition {c['cond']!r}")
            point = t
        cause["_point"] = point
        self.functions.append(f)
        self.causes.append(cause)
        for e in spec["effects"]:
            if e["action"] not in ACTIONS:
                raise ValueError(f"{eq.id}: action must be one of {', '.join(sorted(ACTIONS))}")
            eff = self.effect(self.target(eq, e["target"]), e["action"], sil)
            self.links.append({"function": fid, "cause": cause["id"], "effect": eff["id"],
                               "delay_s": e.get("delay", 0), "system": system})
        return f, cause

    def document(self, today):
        clean = [{k: v for k, v in c.items() if not k.startswith("_")} for c in self.causes]
        return {"format": "varde-ic-matrix/1", "matrix": f"NVR-IM-{self.code}",
                "title": f"Unit {self.code} {self.unit.name}", "plant": "NVR", "unit": self.code,
                "date": today, "source": "opc-ua-sensor-simulator tools/interlock_export.py",
                "functions": self.functions, "causes": clean, "effects": self.effects, "links": self.links}


# ---------------------------------------------------------------------------------------------- the grid
FIXED = ["function", "function name", "level", "sil", "sif", "system", "cause", "tag", "parameter", "condition",
         "limit", "unit", "delay s", "voting", "inhibit max h"]


def grid_csv(doc):
    """The matrix as a cause & effect grid (varde-ic-matrix-csv/1)."""
    fn = {f["id"]: f for f in doc["functions"]}
    eff = doc["effects"]
    pad = [""] * (len(FIXED) - 1)
    rows = [["Cause & effect matrix", doc["matrix"], doc["title"], "varde-ic-matrix-csv/1"], []]
    rows.append(pad + ["effect"] + [e["id"] for e in eff])
    rows.append(pad + ["tag"] + [e["tag"] for e in eff])
    rows.append(pad + ["action"] + [e["action"] for e in eff])
    rows.append(pad + ["safe state"] + [e["safe_state"] for e in eff])
    rows.append(pad + ["reset"] + [e["reset"] for e in eff])
    rows.append(pad + ["override max h"] + [str(e["override"]["max_h"]) if e["override"]["allowed"] else "no"
                                            for e in eff])
    rows.append(FIXED + [""] * len(eff))
    for c in doc["causes"]:
        f = fn[c["function"]]
        lim = c["limit"]
        row = [f["id"], f["name"], f["level"], str(f["sil"] or ""), f["sif"] or "", f["system"], c["id"],
               c["tag"], c["parameter"], c["condition"], num(lim["value"]) if lim else "", lim["unit"] if lim else "",
               str(c["delay_s"]), c["voting"], str(c["inhibit"]["max_h"]) if c["inhibit"]["allowed"] else "no"]
        for e in eff:
            link = next((lk for lk in doc["links"] if lk["cause"] == c["id"] and lk["effect"] == e["id"]), None)
            row.append("" if link is None else ("X" if not link["delay_s"] else f"X+{link['delay_s']}s"))
        rows.append(row)
    out = io.StringIO()
    csv.writer(out, lineterminator="\n").writerows(rows)
    return out.getvalue()


# ---------------------------------------------------------------------------------------------- the reports
def pin(system):
    return "SI" if system != "dcs" else "II"


def reference_csv(m, today, omit, wrong_system, extra):
    """Cross-module references: each connection from both ends."""
    ctl, sis_ctl = f"{m.code}CPM01", f"{m.code}SIS01"
    area = f"U{m.code}"
    conns = []   # (from param, from ctl, to param, to ctl, type)
    for k, f in enumerate(m.functions):
        cause = next(c for c in m.causes if c["function"] == f["id"])
        links = [lk for lk in m.links if lk["function"] == f["id"] and (lk["cause"], lk["effect"]) not in omit]
        if not links:
            continue
        logic = f"{m.code}IF{k + 1:03d}L"
        if f["system"] == "sis":
            status = f"{m.code}SIS{k + 1:03d}.DIGACQA.PVFL"
            for lk in links:
                e, tgt = next(v for v in m._effect_ids.values() if v[0]["id"] == lk["effect"])
                conns.append((status, sis_ctl, f"{tgt['point']}.{tgt['block']}.SI", ctl, "ECI"))
            continue
        flag = (f"{cause['tag']}.DIGACQA.PVFL" if cause["condition"] == "stopped"
                else f"{cause['tag']}.DACA.{FLAG[cause['condition']]}.FL")
        conns.append((flag, ctl, f"{logic}.OFFDELAYA.IN", ctl, ""))
        system = "dcs" if f["id"] in wrong_system else f["system"]
        for lk in links:
            e, tgt = next(v for v in m._effect_ids.values() if v[0]["id"] == lk["effect"])
            conns.append((f"{logic}.OFFDELAYA.OUT", ctl, f"{tgt['point']}.{tgt['block']}.{pin(system)}", ctl, ""))
    conns.extend(extra)
    out = io.StringIO()
    out.write("Cross-Module Reference Report\r\n")
    out.write(f"Server: {SERVER},Generated: {today} 06:00\r\n\r\n")
    out.write("Parameter,Controller,System,Area,Direction,Referenced Parameter,Referenced Controller,"
              "Connection Type\r\n")
    for a, actl, b, bctl, typ in conns:
        out.write(f"{a},{actl},Unit,{area},Upstream,{b},{bctl},{typ}\r\n")
        out.write(f"{b},{bctl},Unit,{area},Downstream,{a},{actl},{typ}\r\n")
    return out.getvalue()


POINT_COLUMNS = ["Point Name", "Point Type", "Controller", "Description", "Text Comment", "Associated Display",
                 "Parent Asset", "OPHIALM.TP", "OPLOALM.TP", "DEVLOALM.TP", "DEVHIALM.TP", "PVHHALM.TP",
                 "PVHIALM.TP", "PVLOALM.TP", "PVLLALM.TP", "PVEUHI", "PVEULO", "EUDESC"]


def cell(v):
    """A field of the point report: text quoted; a negative number as ="-2.5"; NA and NAN as they are."""
    if isinstance(v, (int, float)):
        if math.isinf(v) or math.isnan(v):
            return '"NAN"'
        s = num(v)
        return f'="{s}"' if s.startswith("-") else f'"{s}"'
    return '"' + str(v).replace('"', '""') + '"'


def point_csv(m, today, limit_change, fake_points):
    ctl, sis_ctl = f"{m.code}CPM01", f"{m.code}SIS01"
    disp = f"{m.code}_OVERVIEW"
    rows = []
    for eq in m.unit.equipment:
        for ins in P.instruments_of(eq):
            pv = ins.pv
            if pv.kind == "lv":
                continue   # lab results are not in the DCS
            if pv.kind == "status":
                rows.append([f"{ins.stem}.DIGACQA", "DATAACQ:DIGACQ", ctl, pv.desc, "NA", disp, eq.id,
                             "NA", "NA", "NA", "NA", "NA", "NA", "NA", "NA", "NA", "NA", "NA"])
                continue
            lim = limit_levels(pv.base, pv.lo, pv.hi)
            vals = {k: float(num(float(lim[LEVEL[k]]))) if not math.isinf(float(lim[LEVEL[k]])) else math.inf
                    for k in LEVEL}
            for (point, cond), v in limit_change.items():
                if point == ins.stem:
                    vals[cond] = v
            eu = EU_TEXT.get(pv.eu, pv.eu)
            rows.append([f"{ins.stem}.DACA", "DATAACQ:DATAACQ", ctl, pv.desc, "NA", disp, eq.id,
                         math.inf, math.inf, math.inf, math.inf, vals["HH"], vals["H"], vals["L"], vals["LL"],
                         pv.hi, pv.lo, eu])
            if ins.kind == "loop":
                rows.append([f"{ins.stem}.PIDA", "REGCTL:PID", ctl, pv.desc, "NA", disp, eq.id,
                             95.0, 5.0, math.inf, math.inf, "NA", "NA", "NA", "NA", 100.0, 0.0, "%"])
    for k, f in enumerate(m.functions):
        cause = next(c for c in m.causes if c["function"] == f["id"])
        effs = [e for lk in m.links if lk["function"] == f["id"] for e in m.effects if e["id"] == lk["effect"]]
        what = ", ".join(f"{ACTION_NO[e['action']].lower()} {e['tag']}" for e in effs)
        if f["system"] == "sis":
            rows.append([f"{m.code}SIS{k + 1:03d}.DIGACQA", "DATAACQ:DIGACQ", sis_ctl, f["name"],
                         f"Tripp fra sikkerhetssystemet (SIS): {what}", disp, m.unit.id,
                         "NA", "NA", "NA", "NA", "NA", "NA", "NA", "NA", "NA", "NA", "NA"])
            continue
        logic = f"{m.code}IF{k + 1:03d}L"
        rows.append([logic, "SYSTEM:CONTROLMODULE", ctl, f["name"], "NA", disp, m.unit.id,
                     "NA", "NA", "NA", "NA", "NA", "NA", "NA", "NA", "NA", "NA", "NA"])
        text = (f"{what[0].upper()}{what[1:]} ved {COND_NO[cause['condition']]} på {cause['tag']}, "
                f"{cause['delay_s']} s forsinkelse")
        rows.append([f"{logic}.TEXTCOMMENTA", "UTILITY:TEXTCOMMENT", ctl, "NA", text, disp, m.unit.id,
                     "NA", "NA", "NA", "NA", "NA", "NA", "NA", "NA", "NA", "NA", "NA"])
    rows.extend(fake_points)
    out = io.StringIO()
    out.write("﻿")
    out.write('"Point Report"\r\n')
    out.write(f'"Server: {SERVER}","Generated: {today} 06:00"\r\n\r\n')
    out.write(",".join(f'"{c}"' for c in POINT_COLUMNS) + "\r\n")
    for r in rows:
        out.write(",".join(cell(c) for c in r) + "\r\n")
    return out.getvalue()


# ---------------------------------------------------------------------------------------------- planted
def plant_differences(m):
    """Chooses the differences the reports will carry, and adds the matrix's own error (a cause on no P&ID)."""
    planted = []
    safety = [f for f in m.functions if f["system"] == "dcs-safety"]
    process = [f for f in m.functions if f["system"] == "dcs"
               and next(c for c in m.causes if c["function"] == f["id"])["limit"]]
    if len(safety) < 2 or not process:
        raise ValueError(f"unit {m.code}: needs two DCS safety interlocks and one process interlock with a limit")
    # 1. a matrix link the DCS does not implement
    f1 = safety[0]
    lk = next(lk for lk in m.links if lk["function"] == f1["id"])
    omit = {(lk["cause"], lk["effect"])}
    e1 = next(e for e in m.effects if e["id"] == lk["effect"])
    planted.append({"kind": "missing_in_implementation", "function": f1["id"], "cause": lk["cause"],
                    "effect": lk["effect"], "detail": f"{f1['name']}: {e1['action']} {e1['tag']} is not wired"})
    # 2. a link in the DCS that the matrix does not have: a pump's bearing temperature HH stops it
    pump = next((eq for eq in m.unit.equipment if eq.template == "pump"), None)
    if pump is None or "tb" not in pump.keys:
        raise ValueError(f"unit {m.code}: needs a pump for the link that is not in the matrix")
    tb = stem(pump.keys["tb"])
    logic = f"{m.code}IF900L"
    ctl = f"{m.code}CPM01"
    extra = [(f"{tb}.DACA.PVHHALM.FL", ctl, f"{logic}.OFFDELAYA.IN", ctl, ""),
             (f"{logic}.OFFDELAYA.OUT", ctl, f"{pump.id}.DEVCTLA.SI", ctl, "")]
    planted.append({"kind": "not_in_matrix", "cause_tag": tb, "condition": "HH", "effect_tag": pump.id,
                    "reference": [f"{tb}.DACA.PVHHALM.FL", f"{pump.id}.DEVCTLA.SI"],
                    "detail": f"{pump.id} stops on {tb} HH in the DCS, not in the matrix"})
    # 3. a limit the DCS has configured differently
    f3 = process[0]
    c3 = next(c for c in m.causes if c["function"] == f3["id"])
    t = c3["_point"]
    moved = float(num(c3["limit"]["value"] + (0.05 if c3["condition"] in ("H", "HH") else -0.05) * (t.hi - t.lo)))
    planted.append({"kind": "limit", "function": f3["id"], "cause": c3["id"], "tag": c3["tag"],
                    "condition": c3["condition"], "matrix": c3["limit"]["value"], "implemented": moved,
                    "point": f"{c3['tag']}.DACA", "parameter": f"{FLAG[c3['condition']]}.TP"})
    limit_change = {(c3["tag"], c3["condition"]): moved}
    # 4. a safety interlock wired as a process interlock
    f4 = safety[1]
    planted.append({"kind": "wrong_system", "function": f4["id"], "matrix": f4["system"], "implemented": "dcs",
                    "detail": f"{f4['name']} is wired to the effect's process interlock pin (II), not SI"})
    # 5. the matrix names a cause on a tag that is on no P&ID (it is in the DCS)
    fake = f"{m.code}-FT199"
    first_pump_spec = {"name": f"Unit {m.code} feed low low flow", "level": "PSD-3", "system": "dcs",
                       "cause": {"cond": "LL", "delay": 5},
                       "effects": [{"target": "self", "action": "stop"}]}
    f5, c5 = m.add(pump, first_pump_spec,
                   extra_cause={"tag": fake, "limit": {"value": 40.0, "unit": "m3/h", "alarm": "LL"}})
    planted.append({"kind": "cause_not_on_pid", "function": f5["id"], "cause": c5["id"], "tag": fake,
                    "detail": f"{fake} is in the DCS and the matrix, on no P&ID"})
    fake_points = [[f"{fake}.DACA", "DATAACQ:DATAACQ", ctl, "Feed flow", "NA", f"{m.code}_OVERVIEW", m.unit.id,
                    math.inf, math.inf, math.inf, math.inf, math.inf, math.inf, 60.0, 40.0, 400.0, 0.0, "m³/h"],
                   [logic, "SYSTEM:CONTROLMODULE", ctl, f"{pump.id} high high bearing temperature", "NA",
                    f"{m.code}_OVERVIEW", m.unit.id] + ["NA"] * 11,
                   [f"{logic}.TEXTCOMMENTA", "UTILITY:TEXTCOMMENT", ctl, "NA",
                    f"Stopp {pump.id} ved høy-høy på {tb}, 2 s forsinkelse", f"{m.code}_OVERVIEW", m.unit.id]
                   + ["NA"] * 11]
    return planted, omit, {f4["id"]}, extra, limit_change, fake_points


# ---------------------------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--seed", type=int, default=42, help="must match the server's --seed")
    ap.add_argument("--out", default=str(ROOT / "docs" / "interlocks"))
    ap.add_argument("--date", default=datetime.now().date().isoformat(), help="report date")
    args = ap.parse_args()

    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))
    plant = load_plant(args.config, trains=1, seed=args.seed)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    units = [(a, u) for a in plant.areas for u in a.units]
    dwg_of_unit = {u.path: f"NVR-PID-{u.id[1:]}-01" for _, u in units}

    def write(name, text, encoding="utf-8"):
        # newline="" keeps the line ends each file is written with
        (out / name).write_text(text, encoding=encoding, newline="")

    write("NVR-SD-levels.json", json.dumps({"format": "varde-shutdown-levels/1", "plant": "NVR",
                                            "levels": cfg.get("shutdown_levels", [])}, indent=2,
                                           ensure_ascii=False) + "\n")
    for area, unit in units:
        if not unit.detailed:
            continue
        m = UnitMatrix(plant, area, unit, cfg, dwg_of_unit)
        planted, omit, wrong, extra, limit_change, fake_points = plant_differences(m)
        doc = m.document(args.date)
        name = doc["matrix"]
        write(f"{name}.json", json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
        write(f"{name}.csv", grid_csv(doc))
        write(f"NVR-REF-{m.code}.csv", reference_csv(m, args.date, omit, wrong, extra))
        write(f"NVR-PNT-{m.code}.csv", point_csv(m, args.date, limit_change, fake_points))
        write(f"{name}-planted.json", json.dumps({"matrix": name, "differences": planted}, indent=2,
                                                 ensure_ascii=False) + "\n")
        print(f"{name}: {len(doc['functions'])} functions, {len(doc['causes'])} causes, {len(doc['effects'])} "
              f"effects, {len(doc['links'])} links, {len(planted)} planted differences")
    print(f"Wrote the interlock files to {out}")


if __name__ == "__main__":
    main()
