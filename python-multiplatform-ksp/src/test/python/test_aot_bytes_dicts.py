"""#443 S2: dicts with bytes keys or values (design 4.3.2; agent proposal, not owner-confirmed). A bytes key or value
is held as a str is (kind-1 `tpa_str`; it hashes and compares the same way), and the dict's bytes flag makes its repr
`b'...'`. Red first."""
from __future__ import annotations

from pathlib import Path

import pytest

from test_aot_tier_s1 import _compare, _write
from test_aot_tier_s2a import TUPLE_MAIN
from typedpython import aot

PROGRAM = """
import sys


def main() -> None:
    ws = sys.argv[1].split(",")
    d: dict[str, bytes] = {}
    e: dict[bytes, int] = {}
    for w in ws:
        d[w] = w.encode() * 2
        e[w.encode()] = len(w)
    print(d, e, len(d), len(e))
    k = ws[0].encode()
    print(d[ws[0]], k in e, e.get(b"zz", -1), e[k])
    f = e.copy()
    f[b"new"] = 9
    print(f, f == e, e.keys(), d.values(), d.items())
    for kk in e:
        print(kk, e[kk])
    for w, b in d.items():
        print(w, b)
    del e[k]
    print(e, d.pop(ws[0]), d)


if __name__ == "__main__":
    main()
"""


def test_a_dict_with_bytes_keys_and_values_keeps_cpython_results(tmp_path: Path):
    _compare(tmp_path, PROGRAM, [["a"], ["b,a,ab"], ["\\u00e9,zz,q"]])


MORE = """
import sys


def main() -> None:
    ws = sys.argv[1].split(",")
    s: set[bytes] = set()
    for w in ws:
        s.add(w.encode())
    print(len(s), ws[0].encode() in s)
    lit: dict[bytes, str] = {b"k": "v", b"\\\\x00": "z"}
    nest: dict[str, dict[bytes, bytes]] = {"o": {b"i": b"j"}}
    print(lit, nest, lit[b"k"])
    print(lit[ws[0].encode()])


if __name__ == "__main__":
    main()
"""


def test_a_set_and_nested_dicts_of_bytes_keep_cpython_results(tmp_path: Path):
    _compare(tmp_path, MORE, [["k"], ["a,b"]])


@pytest.mark.parametrize("body, words", [
    ("def f(i: int) -> int:\n    d: dict[tuple[bytes, int], int] = {(b'a', i): 1}\n    return len(d)\n", "outside"),
    ("def f(i: int) -> int:\n    d: dict[bytes, int] = {b'a': 1}\n    return d['a']\n", "are bytes"),
    ("def f(i: int) -> bool:\n    d: dict[bytes, int] = {b'a': 1}\n    e: dict[str, int] = {'a': 1}\n    return d == e\n",
     "does not do"),
])
def test_a_dict_of_bytes_use_with_another_result_is_refused(tmp_path: Path, body: str, words: str):
    with pytest.raises(aot.AotError) as raised:
        aot.generate(_write(tmp_path, body + TUPLE_MAIN))
    assert words in str(raised.value)
