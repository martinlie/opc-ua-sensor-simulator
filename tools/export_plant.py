"""Exports the plant model (the same as the Python server builds from plant.yaml) as JSON for the Rust server.

The tag list, base values and alarm limits come from simulator/plant.py, so they match the P&ID documentation
and the Python server with the same --config, --trains and --seed. Tag parameters are shared per template tag
definition, so the file stays small at 1M tags.

Usage:  python tools/export_plant.py --trains 100 --out plant-100.json

Format (version 1):
  plant      {id, name, namespace}
  params     list of parameter sets: the merged template tag definition (desc, eu, range, noise, ...)
  areas      [{id, name, units: [{id, name, detailed, equipment: [{id, name, template, keys: {key: tag},
                                                                     tags: [[name, kind, vtype, base, rate, params]]}]}]}]
             tags are numbered in file order; paths are <plant>.<area>.<unit>.<equipment>.<tag name>
  loops      [[pv, sp, op]] tag numbers
"""

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from simulator.plant import DEFAULT_CONFIG, load_plant  # noqa: E402
from simulator.server import NAMESPACE_URI  # noqa: E402


def export(plant):
    params, param_ids = [], {}

    def pid(p):
        key = json.dumps(p, sort_keys=True)
        if key not in param_ids:
            param_ids[key] = len(params)
            params.append(p)
        return param_ids[key]

    n = 0
    areas = []
    for a in plant.areas:
        units = []
        for u in a.units:
            eqs = []
            for eq in u.equipment:
                tags = []
                for t in eq.tags:
                    assert t.index == n, "tag order must follow the asset tree"
                    assert t.path == f"{eq.path}.{t.name}"
                    p = {k: v for k, v in t.params.items() if k != "base"}
                    lo, hi = p.get("range", [0, 1])
                    assert (float(lo), float(hi), p.get("desc", ""), p.get("eu", "")) == (t.lo, t.hi, t.desc, t.eu)
                    tags.append([t.name, t.kind, t.vtype, t.base, t.rate, pid(p)])
                    n += 1
                eqs.append({"id": eq.id, "name": eq.name, "template": eq.template,
                            "keys": {k: t.index for k, t in eq.keys.items()}, "tags": tags})
            units.append({"id": u.id, "name": u.name, "detailed": u.detailed, "equipment": eqs})
        areas.append({"id": a.id, "name": a.name, "units": units})
    return {"version": 1, "plant": {"id": plant.id, "name": plant.name, "namespace": NAMESPACE_URI},
            "params": params, "areas": areas,
            "loops": [[pv.index, sp.index, op.index] for pv, sp, op in plant.loops]}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--trains", type=int, default=1)
    ap.add_argument("--seed", type=int, default=42, help="must match the Python server's --seed")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    t0 = time.monotonic()
    plant = load_plant(args.config, trains=args.trains, seed=args.seed)
    doc = export(plant)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(doc, f, separators=(",", ":"))
    print(f"Wrote {len(plant.tags)} tags, {len(plant.equipment)} equipment, {len(doc['params'])} parameter sets "
          f"to {args.out} ({Path(args.out).stat().st_size / 1e6:.1f} MB) in {time.monotonic() - t0:.1f} s")


if __name__ == "__main__":
    main()
