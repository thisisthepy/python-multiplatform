"""#443: `d.get(k)` without a default for a dict of numbers, an `int | None` (typedpython/optionals.py)."""
from __future__ import annotations

from pathlib import Path

import pytest

from test_aot_tier_s1 import _compare
from typedpython import aot, optionals

PROGRAM = '''class Bag:
    counts: dict[str, int]
    flags: dict[int, bool]

    def __init__(self) -> None:
        self.counts = {}
        self.flags = {1: False, 2: True}

    def of(self, w: str) -> int | None:
        return self.counts.get(w)

    def add(self, w: str) -> None:
        self.counts[w] = (self.counts.get(w) or 0) + 1


def table() -> dict[int, float]:
    return {1: 0.0, 2: -2.5}


def look(d: dict[str, int], k: str) -> str:
    n = d.get(k)
    if n is None:
        return "absent"
    return "present " + str(n + 1)


def lead(d: dict[str, int], k: str, m: int) -> int:
    x = d.get(k)
    return x if x is not None else m


def main() -> None:
    d: dict[str, int] = {"zero": 0, "one": 1}
    for k in ["zero", "one", "two"]:
        x = d.get(k)
        print(k, x, look(d, k), lead(d, k, -9), d.get(k), d.get(k) is None, d.get(k) == 0, f"{d.get(k)}|{x}", d.get(k) or 7)
        if d.get(k):
            print("true")
        if not d.get(k):
            print("false")
        if x is not None and x > 0:
            print("positive", x * 2)
    b = Bag()
    for w in "a b a c a".split():
        b.add(w)
    print(b.of("a"), b.of("z"), b.counts.get("b"), b.counts, b.flags.get(1), b.flags.get(3), b.flags.get(2) or False)
    t = table()
    print(t.get(1), t.get(2), t.get(3), table().get(2), (t).get((1)), d.get("on" + "e"))
    e = {"x": 5}
    y: int | None = e.get("x")
    e["x"] = 6
    print(y, e.get("x"), e.get("y"))
    p: dict[tuple[int, int], int] = {(1, 2): 3}
    print(p.get((1, 2)), p.get((2, 1)))
    s: dict[str, str] = {"k": "v"}
    print(s.get("k"), s.get("q"), d.get("two", 4))
    big: dict[int, int] = {1: 2 ** 70}
    print(big.get(1), big.get(2))
    total = 0
    m: dict[int, int] = {i: i for i in range(100)}
    for i in range(200000):
        v = m.get(i % 150)
        if v is not None:
            total += v
    print(total)
    r: dict[str, int] = {"m": -4611686018427387847, "n": -4611686018427387846}
    print(r.get("m"), r.get("n"), r.get("o"))
    fl: dict[str, float] = {"m": -1.6e308, "n": float("nan"), "z": -0.0}
    print(fl.get("m"), fl.get("n"), fl.get("z"), fl.get("q"))
    bo: dict[bool, bool] = {True: False}
    print(bo.get(True), bo.get(False))
    print([r.get(k) or 0 for k in ["m", "z"]])
    while (d.get("one") or 0) > 0:
        d["one"] = (d.get("one") or 0) - 1
        print(d)


if __name__ == "__main__":
    main()
'''

THREADS = '''import threading


class Seen:
    bad: int

    def __init__(self) -> None:
        self.bad = 0


def write(d: dict[int, int]) -> None:
    for i in range(20000):
        d[1] = -4611686018427387847 - (i & 1)
        if i % 3 == 0:
            del d[2]
            d[2] = 0


def read(d: dict[int, int], s: Seen) -> None:
    for _ in range(20000):
        v = d.get(1)
        if v is None or v > -4611686018427387847:
            s.bad += 1
        w = d.get(2)
        if w is not None and w != 0:
            s.bad += 1


def main() -> None:
    d: dict[int, int] = {1: -4611686018427387847, 2: 0}
    s = Seen()
    x = threading.Thread(target=write, args=(d,))
    y = threading.Thread(target=read, args=(d, s))
    x.start()
    y.start()
    x.join()
    y.join()
    print(s.bad, d.get(2), d.get(3))


if __name__ == "__main__":
    main()
'''


@pytest.mark.parametrize("source", [PROGRAM, THREADS], ids=["program", "threads"])
def test_get_is_cpythons(tmp_path: Path, source: str):
    _compare(tmp_path, source, [[]])


@pytest.mark.parametrize("line, says", [
    ('print(d.get("a") + 1)', "`d.get('a')` is `int | None`"),
    ('c = {k: 1 for k in ["a"]}\n    print(c.get("a"))', "annotate the dict"),
    ('print(d.get("a") or d.get("b"))', "gives an optional number"),
])
def test_what_is_refused(tmp_path: Path, line: str, says: str):
    path = tmp_path / "prog.py"
    path.write_text('def main() -> None:\n    d: dict[str, int] = {"a": 0}\n    ' + line
                    + '\n\n\nif __name__ == "__main__":\n    main()\n', encoding="utf-8")
    with pytest.raises(aot.AotError) as e:
        aot.generate(path)
    assert any(says in f.message for f in e.value.findings), [str(f) for f in e.value.findings]
    assert not any("_tpo_" in f.message for f in e.value.findings)


def test_a_get_with_text_values_is_not_touched():
    text = "def f(d: dict[str, str]) -> str | None:\n    return d.get('a')\n"
    assert optionals.rewrite(text) == (text, [])
