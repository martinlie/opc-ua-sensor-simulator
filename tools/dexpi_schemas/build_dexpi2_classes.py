"""Builds dexpi-2.0.1/classes.json, the DEXPI 2.0.1 class model used by tools/dexpi_validate.py.

The DEXPI specification defines its class model in Python files (src/model/**.py in
https://gitlab.com/dexpi/Specification, tag V2.0.1, CC BY 4.0). This script reads those files with `ast`
and never runs them. It extracts:

  classes    qualified name (e.g. Plant/ProcessEquipment.CentrifugalPump) -> abstract flag, supertypes and
             properties (kind composition/reference/data, type names, lower/upper multiplicity), including
             properties added through templates
  datatypes  aggregated data types (PhysicalQuantity, MultiLanguageString, Point, ...) and their properties
  enums      enumerations defined in the Python files, with their literals
  open_enum_packages
             packages whose enumerations are read from spreadsheets (.ods) by the spec tooling; their
             literals are not in the Python files, so they cannot be checked from this model

Usage: python tools/dexpi_schemas/build_dexpi2_classes.py <checkout of dexpi/Specification at V2.0.1>
"""

import ast
import json
import sys
from pathlib import Path

OUT = Path(__file__).parent / "dexpi-2.0.1" / "classes.json"
ROOTS = {"BUILTIN": ["Builtin"]}
CLASS_CALLS = {"CONCRETE_CLASS", "ABSTRACT_CLASS"}
PROP_CALLS = {"DATA_PROPERTY": "data", "COMPOSITION_PROPERTY": "composition", "REFERENCE_PROPERTY": "reference"}


def qualify(path):
    return path[0] + "/" + ".".join(path[1:]) if len(path) > 1 else path[0]


class Reader:
    def __init__(self):
        self.aliases = dict(ROOTS)
        self.classes, self.datatypes, self.enums, self.templates = {}, {}, {}, {}
        self.props = []          # (owner path, name, prop) resolved after all files are read
        self.params = {}         # data type parameters: qualified name -> types
        self.open_enum_packages = []

    def resolve(self, node):
        """Expression -> list of paths (more than one for unions such as BUILTIN.Undefined | BUILTIN.String)."""
        if isinstance(node, ast.Name):
            return [self.aliases.get(node.id, [node.id])]
        if isinstance(node, ast.Attribute):
            return [p + [node.attr] for p in self.resolve(node.value)]
        if isinstance(node, ast.Subscript):          # PhysicalQuantity[{'UnitType': ...}]: parameter ignored
            return self.resolve(node.value)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            return self.resolve(node.left) + self.resolve(node.right)
        return []

    def target(self, node):
        if isinstance(node, ast.Name) and node.id not in self.aliases:
            return None
        paths = self.resolve(node)
        return paths[0] if paths else None

    @staticmethod
    def kw(call, name, default=None):
        for k in call.keywords:
            if k.arg == name:
                return k.value
        return default

    def const(self, node, default=None):
        if node is None:
            return default
        try:
            return ast.literal_eval(node)
        except ValueError:
            return default

    def read(self, path):
        for st in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(st, ast.Expr) and isinstance(st.value, ast.Call) and isinstance(st.value.func, ast.Name):
                if st.value.func.id in ("read_enums_from_ods", "read_uom_from_ods"):
                    pkg = self.kw(st.value, "package")
                    if pkg is not None:
                        self.open_enum_packages.append(qualify(self.resolve(pkg)[0]))
                continue
            if not isinstance(st, ast.Assign):
                continue
            value = st.value
            call = value.func.id if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) else None
            for tgt in st.targets:
                if isinstance(tgt, ast.Name):
                    if call in ("MODEL", "TEMPLATE_MODEL"):
                        self.aliases[tgt.id] = [self.const(self.kw(value, "name"))]
                    elif call == "PACKAGE" or call is None:
                        # alias such as DATA_TYPES = Core.DataTypes, or X = Plant.Pkg = PACKAGE()
                        other = [t for t in st.targets if not isinstance(t, ast.Name)]
                        src = self.target(other[0]) if other else (self.resolve(value) or [None])[0]
                        if src:
                            self.aliases[tgt.id] = src
                    continue
                path = self.target(tgt)
                if path is None or call is None:
                    continue
                self.define(path, call, value)

    def define(self, path, call, value):
        name = qualify(path)
        if call in CLASS_CALLS:
            c = self.classes.setdefault(name, {"abstract": False, "super": [], "props": {}})
            c["abstract"] = call == "ABSTRACT_CLASS"
            sup = self.kw(value, "superTypes")
            c["super"] = [qualify(p) for e in (sup.elts if sup is not None else []) for p in self.resolve(e)]
            tpl = self.kw(value, "templates")
            for e in (tpl.elts if tpl is not None else []):
                for p in self.resolve(e):
                    self.props.append((path, p[-1], ("template", qualify(p))))
        elif call in PROP_CALLS:
            upper = self.kw(value, "upper")
            prop = {"kind": PROP_CALLS[call],
                    "type": [qualify(p) for p in self.resolve(self.kw(value, "type"))],
                    "lower": self.const(self.kw(value, "lower"), 0),
                    "upper": None if upper is None or self.const(upper) is None else self.const(upper)}
            if path[0].endswith("Templates"):
                self.templates[name] = prop
            else:
                self.props.append((path[:-1], path[-1], prop))
        elif call == "DATA_TYPE_PARAMETER":
            # e.g. Core.QualifiedValue.Type = PhysicalQuantity | Double; properties typed with it get its types
            self.params[name] = [qualify(p) for p in self.resolve(self.kw(value, "type"))]
        elif call in ("AGGREGATED_DATA_TYPE", "ABSTRACT_DATA_TYPE"):
            self.datatypes.setdefault(name, {"kind": call.split("_")[0].lower(), "props": {}})
        elif call == "ENUMERATION":
            self.enums.setdefault(name, [])
        elif call == "ENUMERATION_LITERAL":
            self.enums.setdefault(qualify(path[:-1]), []).append(path[-1])

    def finish(self):
        missing = []
        for owner, name, prop in self.props:
            if isinstance(prop, tuple):
                prop = self.templates.get(prop[1])
                if prop is None:
                    missing.append(f"{qualify(owner)}.{name}")
                    continue
            o = qualify(owner)
            holder = self.classes.get(o) or self.datatypes.get(o)
            if holder is None:
                missing.append(o)
                continue
            holder["props"][name] = prop
        for holder in list(self.classes.values()) + list(self.datatypes.values()):
            for prop in holder["props"].values():
                prop["type"] = [t for x in prop["type"] for t in self.params.get(x, [x])]
        return missing


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    src = Path(sys.argv[1]) / "src" / "model"
    r = Reader()
    # properties are attached in finish(), so file order does not matter; each file declares its own aliases
    for f in sorted(src.rglob("*.py")):
        r.read(f)
    missing = r.finish()
    if missing:
        print(f"{len(missing)} unresolved owners/templates, e.g. {missing[:5]}", file=sys.stderr)
    out = {"source": "gitlab.com/dexpi/Specification tag V2.0.1, src/model (CC BY 4.0)",
           "classes": dict(sorted(r.classes.items())), "datatypes": dict(sorted(r.datatypes.items())),
           "enums": dict(sorted(r.enums.items())), "open_enum_packages": sorted(set(r.open_enum_packages))}
    OUT.write_text(json.dumps(out, indent=1), encoding="utf-8")
    print(f"{len(r.classes)} classes, {len(r.datatypes)} data types, {len(r.enums)} enumerations -> {OUT}")


if __name__ == "__main__":
    main()
