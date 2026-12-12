"""#443 S2: bytes in a list (this step), a dict and a class field (later steps) (design 4.3.2; agent proposal, not
owner-confirmed). A list[bytes] is a `tpa_str_list` of kind-1 items: it sorts and compares by code point, which is the
bytes' order, and prints each item as `b'...'`. Red first."""
from __future__ import annotations

from pathlib import Path

import pytest

from test_aot_tier_s1 import _compare, _write
from test_aot_tier_s2a import TUPLE_MAIN
from typedpython import aot

LIST = """
import sys


def tag(bs: list[bytes], n: int) -> list[bytes]:
    bs.append(str(n).encode())
    return bs


def main() -> None:
    ws = sys.argv[1].split(",")
    bs: list[bytes] = []
    for w in ws:
        bs.append(w.encode())
    print(bs, len(bs), bs[0], bs[-1][0:2])
    bs.sort()
    print(bs, b"a" in bs, bs.count(bs[0]), bs.index(bs[0]))
    for b in bs:
        print(b, len(b))
    cs = bs[:]
    cs.reverse()
    print(cs == bs, cs, cs.pop())
    ds = [b"x", ws[0].encode()]
    es = tag(ds, len(ws))
    print(ds, es, b"x" in es, str(es), f"{es}")


if __name__ == "__main__":
    main()
"""

def test_a_list_of_bytes_keeps_cpython_results(tmp_path: Path):
    _compare(tmp_path, LIST, [["a"], ["b,a,ab,é"], ["zz,a,zz"]])



@pytest.mark.parametrize("body, words", [
    ("def f(i: int) -> bool:\n    xs: list[bytes] = [b'a']\n    return 'a' in xs\n", "bytes"),
    ("def f(i: int) -> bool:\n    xs: list[bytes] = [b'a']\n    ys = ['a']\n    return xs == ys\n", "two types"),
    ("def f(i: int) -> int:\n    xs: list[bytes] = [b'a']\n    print(','.join(xs))\n    return 0\n", "not list[str]"),
])
def test_a_list_of_bytes_use_with_another_result_is_refused(tmp_path: Path, body: str, words: str):
    with pytest.raises(aot.AotError) as raised:
        aot.generate(_write(tmp_path, body + TUPLE_MAIN))
    assert words in str(raised.value)
