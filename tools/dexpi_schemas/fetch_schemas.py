"""Downloads the official schemas that tools/dexpi_validate.py validates against.

The schemas are third-party files and are not stored in this repository. Each download is pinned to a released
version and checked against a SHA-256 hash, so validation is reproducible:

  proteus-4.2/ProteusPIDSchema_4.2.xsd   Proteus P&ID schema 4.2 (DEXPI 1.3), github.com/ProteusXML/proteusxml
  dexpi-2.0.1/DEXPI_XML_Schema.xsd       DEXPI 2.0.1 XML schema, gitlab.com/dexpi/Specification tag V2.0.1
  dexpi-2.0.1/reference_pid.xml          the official DEXPI 2.0.1 example P&ID (used by --selftest)

dexpi-2.0.1/classes.json (the DEXPI 2.0.1 class model) is committed; it is derived from the specification's model
sources by build_dexpi2_classes.py.

Usage: python tools/dexpi_schemas/fetch_schemas.py
"""

import hashlib
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).parent
DEXPI = "https://gitlab.com/dexpi/Specification/-/raw/V2.0.1/src/documentation/_static/"
PROTEUS = "https://raw.githubusercontent.com/ProteusXML/proteusxml/f2f4a2bf1c0c45716e5dc469d1ef6f9ee03d90a9/"
FILES = [
    ("proteus-4.2/ProteusPIDSchema_4.2.xsd", PROTEUS + "ProteusPIDSchema%204.2.xsd",
     "5aa98d078d1768a9f89756c5ac5673d6a85224bb45d0ec74a49060f0098ade33"),
    ("dexpi-2.0.1/DEXPI_XML_Schema.xsd", DEXPI + "DEXPI_XML_Schema.xsd",
     "0bd6568b7c52fd59ac4ef6d8547ab2b2aa890c009a3a1bfbc5d7cc18c53b36e6"),
    ("dexpi-2.0.1/reference_pid.xml", DEXPI + "reference_pid.xml",
     "acd39c74292aef3f6f00581fc78b05814acf2318815abd28c14ebefba12fdd94"),
]


def main():
    failed = False
    for rel, url, sha in FILES:
        path = HERE / rel
        if path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() == sha:
            print(f"ok          {rel}")
            continue
        req = urllib.request.Request(url, headers={"User-Agent": "dexpi-schema-fetch"})
        with urllib.request.urlopen(req, timeout=60) as r:
            body = r.read()
        got = hashlib.sha256(body).hexdigest()
        if got != sha:
            print(f"MISMATCH    {rel}: sha256 {got}, expected {sha} - not saved", file=sys.stderr)
            failed = True
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        print(f"downloaded  {rel} ({len(body) // 1024} kB)")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
