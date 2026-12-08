"""Validates DEXPI exports against the official schemas in tools/dexpi_schemas/.

  DEXPI 1.3 (Proteus XML)  ProteusPIDSchema 4.2 (github.com/ProteusXML/proteusxml)
  DEXPI 2.0 (DEXPI XML)    DEXPI_XML_Schema.xsd 2.0.1 (gitlab.com/dexpi/Specification, tag V2.0.1),
                           plus checks against the DEXPI 2.0.1 class model (dexpi-2.0.1/classes.json):
                           every object type is a concrete class, every property exists on that class,
                           compositions/references/data are used as declared, references resolve and
                           enumeration literals exist.

Usage: python tools/dexpi_schemas/fetch_schemas.py              (once: downloads the official schemas)
       python tools/dexpi_validate.py [files or folders ...]   (default: docs/pid/dexpi and docs/pid/dexpi2)
       python tools/dexpi_validate.py --selftest               (the official DEXPI 2.0.1 example must pass)
Exit code 1 if any file fails. Needs lxml (requirements-dev.txt).
"""

import argparse
import collections
import json
import sys
from pathlib import Path

from lxml import etree

ROOT = Path(__file__).resolve().parents[1]
SCHEMAS = ROOT / "tools" / "dexpi_schemas"
PROTEUS_XSD = SCHEMAS / "proteus-4.2" / "ProteusPIDSchema_4.2.xsd"
DEXPI2_XSD = SCHEMAS / "dexpi-2.0.1" / "DEXPI_XML_Schema.xsd"
DEXPI2_CLASSES = SCHEMAS / "dexpi-2.0.1" / "classes.json"


def schema(path):
    if not path.exists():
        sys.exit(f"{path} is missing: run python tools/dexpi_schemas/fetch_schemas.py first")
    return etree.XMLSchema(etree.parse(str(path)))


def xsd_errors(xsd, doc):
    if xsd.validate(doc):
        return []
    return [f"line {e.line}: {e.message}" for e in xsd.error_log]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="*", default=[str(ROOT / "docs" / "pid" / "dexpi"),
                                                  str(ROOT / "docs" / "pid" / "dexpi2")])
    ap.add_argument("--max", type=int, default=10, help="errors to print per file")
    ap.add_argument("--selftest", action="store_true", help="validate the official DEXPI 2.0.1 example")
    args = ap.parse_args()
    if args.selftest:
        args.paths = [str(SCHEMAS / "dexpi-2.0.1" / "reference_pid.xml")]
        if not Path(args.paths[0]).exists():
            sys.exit("reference_pid.xml is missing: run python tools/dexpi_schemas/fetch_schemas.py first")

    files = []
    for p in map(Path, args.paths):
        files += sorted(p.glob("*.xml")) if p.is_dir() else [p] if p.exists() else []
    if not files:
        sys.exit("no files to validate")
    proteus = dexpi2 = model = None
    failed = 0
    for f in files:
        doc = etree.parse(str(f))
        root = doc.getroot().tag
        if root == "PlantModel":
            proteus = proteus or schema(PROTEUS_XSD)
            errors, kind = xsd_errors(proteus, doc), "DEXPI 1.3 / Proteus 4.2"
        elif root == "Model":
            dexpi2 = dexpi2 or schema(DEXPI2_XSD)
            if model is None:
                import dexpi2_model
                model = dexpi2_model.ClassModel(json.loads(DEXPI2_CLASSES.read_text(encoding="utf-8")))
            errors = xsd_errors(dexpi2, doc)
            if not errors:
                errors = model.check(doc)
            kind = "DEXPI 2.0.1"
        else:
            errors, kind = [f"unknown root element <{root}>"], "?"
        if errors:
            failed += 1
            print(f"FAIL {f.name} ({kind}): {len(errors)} errors")
            # group by message, show the first line each one occurs on
            groups, first = collections.Counter(), {}
            for e in errors:
                where, _, msg = e.partition(": ") if e.startswith("line ") else ("", "", e)
                groups[msg] += 1
                first.setdefault(msg, where)
            for msg, n in groups.most_common(args.max):
                print(f"   {n:4d}x {msg}" + (f"  (first at {first[msg]})" if first[msg] else ""))
        else:
            print(f"ok   {f.name} ({kind})")
    print(f"{len(files) - failed} of {len(files)} files valid")
    if model is not None and model.unchecked_literals:
        # literals of spreadsheet-defined enumerations (units, Plant/Enumerations) are not in the class model
        print("not checkable from the class model (enumeration literals defined in the spec's .ods files): "
              + ", ".join(sorted(model.unchecked_literals)))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).parent))
    main()
