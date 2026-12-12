"""#443 S2: sorting a list of tuples with a bool element (design 4.3.2; agent proposal, not owner-confirmed).

A bool element list holds 0 and 1, which order and compare as CPython orders False and True (bool is an int
subclass), so the keyed sort takes it as an int column. Red first.
"""
from __future__ import annotations

from pathlib import Path

from test_aot_tier_s1 import _compare

PROGRAM = """
import sys


def main() -> None:
    ns = [int(a) for a in sys.argv[1].split(",")]
    ps: list[tuple[int, bool]] = []
    qs: list[tuple[bool, str]] = []
    for n in ns:
        ps.append((n % 3, n > 2))
        qs.append((n % 2 == 0, str(n)))
    ps.sort()
    print(ps)
    ps.sort(reverse=len(ns) > 1)
    print(ps)
    qs.sort()
    print(qs)
    for a, b in ps:
        print(a, b)
    ws = sorted(ns, key=lambda n: n > 2)
    print(ws)
    vs = sorted(ns, key=lambda n: (n > 2, -n), reverse=True)
    print(vs)


if __name__ == "__main__":
    main()
"""


def test_a_list_of_tuples_with_a_bool_element_sorts_as_cpython(tmp_path: Path):
    _compare(tmp_path, PROGRAM, [["1"], ["3,1,4,1,5,9,2,6"], ["0,0,3,3,4000000000"]])
