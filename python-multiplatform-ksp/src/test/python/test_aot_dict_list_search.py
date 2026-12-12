"""#443 S2: searching a list of dicts and comparing two lists of dicts (design 4.3.2; agent proposal, not
owner-confirmed).

CPython compares each pair by identity first, then by value (dict_equal); a list of dicts of int, str or dict values
does the same in the AOT program. Float values stay refused (a NaN equals itself by identity: aot/identity). Red
first.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from test_aot_tier_s1 import _compare, _write
from test_aot_tier_s2a import TUPLE_MAIN
from typedpython import aot

PROGRAM = """
import sys


def main() -> None:
    ns = [int(a) for a in sys.argv[1].split(",")]
    ds: list[dict[str, int]] = []
    for n in ns:
        d: dict[str, int] = {"n": n, "m": n % 3}
        ds.append(d)
    probe: dict[str, int] = {"m": ns[0] % 3, "n": ns[0]}
    miss: dict[str, int] = {"n": -1}
    print(probe in ds, miss in ds, miss not in ds, ds.count(probe), ds.index(probe))
    es: list[dict[str, int]] = []
    for d2 in ds:
        es.append(d2)
    print(es == ds, es != ds)
    es.append(miss)
    print(es == ds, es != ds)
    ds.remove(probe)
    print(ds, len(ds))
    xs = [{"a": 1}]
    ys = [{"b": 2}]
    print(xs.index({"a": 1}), {"a": 1} in xs, xs == ys, xs != ys)
    if len(ds) > 0:
        first = ds[0]
        print(first in ds, ds.index(first))


if __name__ == "__main__":
    main()
"""


def test_a_list_of_dicts_is_searched_and_compared_as_cpython(tmp_path: Path):
    _compare(tmp_path, PROGRAM, [["1"], ["3,1,4,1,5"], ["4000000000,2,2"]])


@pytest.mark.parametrize("body, words", [
    ("def f(i: int) -> bool:\n    d: dict[str, float] = {'a': i * 0.5}\n    ds = [d]\n    return d in ds\n",
     "identity"),
    ("def f(i: int) -> bool:\n    d: dict[str, float] = {'a': i * 0.5}\n    ds = [d]\n    es = [d]\n    return ds == es\n",
     "identity"),
    ("def f(i: int) -> bool:\n    d: dict[str, int] = {'a': i}\n    ds = [d]\n    es = [d]\n    return ds < es\n",
     "TypeError"),
])
def test_a_list_of_dicts_use_with_another_result_is_refused(tmp_path: Path, body: str, words: str):
    with pytest.raises(aot.AotError) as raised:
        aot.generate(_write(tmp_path, body + TUPLE_MAIN))
    assert words in str(raised.value)
