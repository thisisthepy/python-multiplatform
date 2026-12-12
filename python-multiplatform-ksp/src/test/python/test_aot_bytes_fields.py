"""#443 S2: a bytes class field (design 4.3.2; agent proposal, not owner-confirmed). A bytes field holds a reference
to the bytes object, as a str field does. Red first."""
from __future__ import annotations

from pathlib import Path

from test_aot_tier_s1 import _compare

PROGRAM = """
import sys


class Packet:
    tag: int
    body: bytes

    def __init__(self, tag: int, body: bytes) -> None:
        self.tag = tag
        self.body = body

    def size(self) -> int:
        return len(self.body)


def main() -> None:
    p = Packet(int(sys.argv[1]), sys.argv[2].encode())
    print(p.tag, p.body, p.size(), p.body[0], p.body[1:])
    p.body = p.body + b"!"
    q = p.body
    p.body = b""
    print(q, p.body, p.size(), q == b"!" or len(q) > 1)


if __name__ == "__main__":
    main()
"""


def test_a_bytes_field_keeps_cpython_results(tmp_path: Path):
    _compare(tmp_path, PROGRAM, [["1", "a"], ["7", "\\u00e9x"], ["-3", "zz"]])


MANY = """
import sys


class Rec:
    key: bytes
    n: int

    def __init__(self, key: bytes, n: int) -> None:
        self.key = key
        self.n = n


def main() -> None:
    ws = sys.argv[1].split(",")
    rs: list[Rec] = []
    for w in ws:
        rs.append(Rec(w.encode(), len(w)))
    for r in rs:
        r.key = r.key * 2
    tmp = Rec(b"t", 0)
    r0 = rs[0]
    tmp.key = tmp.key + r0.key
    print(tmp.key, len(rs))
    for r in rs:
        print(r.key, r.n)


if __name__ == "__main__":
    main()
"""


def test_bytes_fields_of_many_objects_keep_cpython_results(tmp_path: Path):
    _compare(tmp_path, MANY, [["a"], ["ab,c,\\u00e9"]])
