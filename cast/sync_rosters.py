"""Copies the canonical cast rosters into this repo: ../source-roster/canonical/*.cast.json -> cast/rosters/.

The copies in cast/rosters/ are GENERATED; edit the canonical file, then run:
    python cast/sync_rosters.py [--src DIR]
It refuses to copy anything when a roster fails the schema or region-guard check.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from cast_snapshot import validate_roster  # noqa: E402

DEFAULT_SRC = os.path.normpath(os.path.join(HERE, "..", "..", "source-roster", "canonical"))


def main(argv=None) -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=DEFAULT_SRC)
    ap.add_argument("--dst", default=os.path.join(HERE, "rosters"))
    a = ap.parse_args(argv)
    paths = sorted(glob.glob(os.path.join(a.src, "*.cast.json")))
    if not paths:
        print("no *.cast.json in %s" % a.src)
        return 1
    bad = False
    for p in paths:
        with open(p, encoding="utf-8") as fh:
            doc = json.load(fh)
        errs = validate_roster(doc)
        if errs:
            bad = True
            print("REFUSED %s: %s" % (os.path.basename(p), "; ".join(errs)))
    if bad:
        return 1
    os.makedirs(a.dst, exist_ok=True)
    for p in paths:
        shutil.copyfile(p, os.path.join(a.dst, os.path.basename(p)))
        print("copied %s" % os.path.basename(p))
    return 0


if __name__ == "__main__":
    sys.exit(main())
