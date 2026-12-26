"""How many tests of each tier the ASan + UBSan job ran, and a failure where that is none (#443).

    ran.py --shard K/N report.xml      the report is pytest's --junitxml of that shard

A green job says nothing about a tier whose tests were not selected, or were all skipped. So every
file of the shard must have run at least one test, and the whole split must hold a file of each tier.
Together the shards then ran every tier. A skipped test does not count as run; a failed one does,
and pytest reports it."""
from __future__ import annotations

import argparse
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

import shard

TIERS = {"k": "K", "o": "O", "s": "S", "t": "T", "d": "__del__"}


def tier(file: str) -> str:
    """The AOT tier a test file is about, from its name; "other" for the rest."""
    name = Path(file).name
    if found := re.match(r"test_aot_tier_([a-z])\d", name):
        if found[1] not in TIERS:
            raise SystemExit(f"ran.py: {name} is of a tier this file does not know; add it to TIERS")
        return TIERS[found[1]]
    if name.startswith("test_aot_threads_"):
        return "T"
    return "__del__" if name.startswith("test_aot_del_") else "other"


def counts(report: Path, files: list[str]) -> tuple[Counter[str], Counter[str]]:
    """Of each file: the tests that ran, and those that were skipped."""
    modules = {f.removesuffix(".py").replace("/", "."): f for f in files}
    ran: Counter[str] = Counter()
    skipped: Counter[str] = Counter()
    for case in ET.parse(report).getroot().iter("testcase"):
        where = case.get("classname", "")
        # A test in a class has the class behind the module.
        file = next((f for m, f in modules.items() if where == m or where.startswith(m + ".")), None)
        if file is not None:
            (skipped if case.find("skipped") is not None else ran)[file] += 1
    return ran, skipped


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="ran.py")
    parser.add_argument("--shard", required=True, metavar="K/N")
    parser.add_argument("report", type=Path)
    args = parser.parse_args(argv)
    k, n = (int(x) for x in args.shard.split("/"))
    every = shard.test_files(sanitized=True)
    files = shard.shard(every, k, n)
    ran, skipped = counts(args.report, files)
    print(f"Tests run under ASan + UBSan, shard {k} of {n}:")
    for name in (*TIERS.values(), "other"):
        mine = [f for f in files if tier(f) == name]
        print(f"  {name:8} {sum(ran[f] for f in mine):5} run, {sum(skipped[f] for f in mine):3} skipped, "
              f"in {len(mine)} of {sum(tier(f) == name for f in every)} files")
    wrong = [f"tier {name} has no test file" for name in TIERS.values() if not any(tier(f) == name for f in every)]
    wrong += [f"{f}: no test ran ({skipped[f]} skipped)" for f in files if not ran[f]]
    for line in wrong:
        print(f"ran.py: {line}", file=sys.stderr)
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
