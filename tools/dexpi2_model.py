"""Checks DEXPI 2.0.1 XML objects against the DEXPI class model (tools/dexpi_schemas/dexpi-2.0.1/classes.json).

The XSD only checks the generic structure (Model/Object/Data/...). This checks what the XSD cannot:
  - every Object type is a known, concrete class
  - every Components/References/Data property exists on the object's class (or a ClassExtension declared
    in the file for one of its supertypes) and is used as declared: compositions hold objects of the
    property's type, references point at objects of the right type, data values have the right type
  - multiplicities (lower/upper bounds)
  - ids are unique and every #id reference resolves
  - enumeration literals exist (for enumerations defined in the model's Python sources; literals of the
    spreadsheet-defined enumerations such as units cannot be checked and are reported as a count)
"""

import collections

KNOWN_MODELS = {"https://data.dexpi.org/models/2.0.1/Core.xml": "Core",
                "https://data.dexpi.org/models/2.0.1/Plant.xml": "Plant",
                "https://data.dexpi.org/models/2.0.1/Process.xml": "Process"}
PRIMITIVE = {"String": {"Builtin/String", "Builtin/AnyURI"}, "Double": {"Builtin/Double"},
             "Integer": {"Builtin/Integer", "Builtin/UnsignedByte"}, "Boolean": {"Builtin/Boolean"},
             "DateTime": {"Builtin/DateTime"}}


class ClassModel:
    def __init__(self, data):
        self.classes = data["classes"]
        self.datatypes = data["datatypes"]
        self.enums = data["enums"]
        self.open_packages = tuple(p + "." for p in data["open_enum_packages"])
        self._anc = {}
        self.unchecked_literals = collections.Counter()

    def ancestors(self, cls):
        if cls not in self._anc:
            seen, todo = {cls}, [cls]
            while todo:
                for s in self.classes.get(todo.pop(), {}).get("super", []):
                    if s not in seen:
                        seen.add(s)
                        todo.append(s)
            self._anc[cls] = seen
        return self._anc[cls]

    def props(self, cls, extensions):
        out = {}
        for a in self.ancestors(cls):
            for name, p in self.classes.get(a, {}).get("props", {}).items():
                out.setdefault(name, p)
            for name, p in extensions.get(a, {}).items():
                out[name] = p
        return out

    # ------------------------------------------------------------------ file
    def check(self, doc):
        root = doc.getroot()
        self.errors = []
        self.prefix = {}
        for imp in root.findall("Import"):
            model = KNOWN_MODELS.get(imp.get("source"))
            if model is None:
                self.err(imp, f"unknown import source {imp.get('source')}")
            self.prefix[imp.get("prefix")] = model
        self.extensions = self.read_extensions(root)
        self.ids = {}
        for o in root.iter("Object"):
            if o.get("id"):
                if o.get("id") in self.ids:
                    self.err(o, f"duplicate id {o.get('id')}")
                self.ids[o.get("id")] = o
        objects = root.findall("Object")
        if not objects:
            self.err(root, "no Object in the model")
        for o in objects:
            self.check_object(o, None)
        return self.errors

    def err(self, e, msg):
        self.errors.append(f"line {e.sourceline}: {msg}")

    def name(self, ref):
        """'Plant/Piping.Pipe' with import prefix -> model-qualified name; '/X.y' -> this file."""
        prefix, _, rest = ref.partition("/")
        if prefix == "":
            return "/" + rest
        return f"{self.prefix.get(prefix, prefix)}/{rest}"

    def read_extensions(self, root):
        """ClassExtension elements of this file: base class -> {'/Extension.Property': property}."""
        ext = collections.defaultdict(dict)
        kinds = {"CompositionProperty": "composition", "ReferenceProperty": "reference", "DataProperty": "data"}
        for ce in root.iter("ClassExtension"):
            base = self.name(ce.get("baseType", ""))
            if base not in self.classes:
                self.err(ce, f"ClassExtension {ce.get('name')} extends unknown class {base}")
            for p in ce:
                if p.tag in kinds:
                    ref = p.find("DataTypeReference") if p.tag == "DataProperty" else p.find("ClassReference")
                    t = ref.get("type", "") if ref is not None else ""
                    if not t:
                        self.err(p, f"{ce.get('name')}.{p.get('name')}: only a single DataTypeReference/"
                                    "ClassReference type is supported by this checker")
                    elif self.name(t) not in self.classes and self.name(t) not in self.datatypes:
                        self.err(p, f"{ce.get('name')}.{p.get('name')}: unknown type {t}")
                    upper = p.get("upper")
                    ext[base][f"/{ce.get('name')}.{p.get('name')}"] = {
                        "kind": kinds[p.tag], "type": [self.name(t)] if t else [],
                        "lower": int(p.get("lower", 0)), "upper": None if upper in (None, "*") else int(upper)}
        return ext

    # ------------------------------------------------------------------ objects
    def check_object(self, o, allowed):
        cls = self.name(o.get("type", ""))
        c = self.classes.get(cls)
        if c is None:
            self.err(o, f"unknown class {cls}")
            return
        if c["abstract"]:
            self.err(o, f"abstract class {cls} cannot be instantiated")
        if allowed and not (self.ancestors(cls) & set(allowed)):
            self.err(o, f"{cls} is not a {' or '.join(allowed)}")
        props = self.props(cls, self.extensions)
        counts = collections.Counter()
        for child in o:
            if child.tag not in ("Components", "References", "Data"):
                continue
            pname = child.get("property")
            key = self.name(pname) if "/" in pname else pname
            p = props.get(key)
            if p is None:
                self.err(child, f"{cls} has no property {pname}")
                continue
            kind = {"Components": "composition", "References": "reference", "Data": "data"}[child.tag]
            if p["kind"] != kind:
                self.err(child, f"{cls}.{pname} is a {p['kind']} property, written as <{child.tag}>")
                continue
            if child.tag == "Components":
                for v in child:
                    counts[key] += 1
                    if v.tag == "Object":
                        self.check_object(v, p["type"])
                    else:
                        self.check_ref(v, v.get("object", ""), p["type"], f"{cls}.{pname}")
            elif child.tag == "References":
                for r in child.get("objects", "").split():
                    counts[key] += 1
                    self.check_ref(child, r, p["type"], f"{cls}.{pname}")
            else:
                counts[key] += self.check_data(child, p["type"], f"{cls}.{pname}")
        for name, p in props.items():
            n = counts[name]
            if n < p["lower"]:
                self.err(o, f"{cls}.{name} needs at least {p['lower']} value(s), has {n}")
            if p["upper"] is not None and n > p["upper"]:
                self.err(o, f"{cls}.{name} allows at most {p['upper']} value(s), has {n}")

    def check_ref(self, e, ref, types, what):
        if not ref.startswith("#"):
            return  # reference by name into another file: not resolvable here
        target = self.ids.get(ref[1:])
        if target is None:
            self.err(e, f"{what}: {ref} does not resolve")
            return
        tcls = self.name(target.get("type", ""))
        if not (self.ancestors(tcls) & set(types)):
            self.err(e, f"{what}: {ref} is a {tcls}, expected {' or '.join(types)}")

    def check_data(self, d, types, what):
        n = 0
        for v in d:
            n += 1
            if v.tag in PRIMITIVE:
                if not (PRIMITIVE[v.tag] & set(types)):
                    self.err(v, f"{what}: <{v.tag}> value, property type is {' | '.join(types)}")
            elif v.tag == "AggregatedDataValue":
                t = self.name(v.get("type", ""))
                if t not in types:
                    self.err(v, f"{what}: value of type {t}, property type is {' | '.join(types)}")
                dt = self.datatypes.get(t)
                if dt is None:
                    self.err(v, f"{what}: unknown data type {t}")
                    continue
                for sub in v.findall("Data"):
                    sp = dt["props"].get(sub.get("property"))
                    if sp is None:
                        self.err(sub, f"{t} has no property {sub.get('property')}")
                    else:
                        self.check_data(sub, sp["type"], f"{t}.{sub.get('property')}")
            elif v.tag == "DataReference":
                ref = self.name(v.get("data", ""))
                enum, _, literal = ref.rpartition(".")
                if enum not in types and not any(t.startswith(("Core/PhysicalQuantities.",)) for t in types):
                    self.err(v, f"{what}: {ref} is not a value of {' | '.join(types)}")
                if enum in self.enums:
                    if literal not in self.enums[enum]:
                        self.err(v, f"{what}: {enum} has no literal {literal}")
                elif enum.startswith(self.open_packages):
                    self.unchecked_literals[ref] += 1
                else:
                    self.err(v, f"{what}: unknown enumeration {enum}")
        return n
