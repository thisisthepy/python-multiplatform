"""#443: module-level lists that are only read, in the AOT mode (typedpython/aot/modlists.py)."""
from __future__ import annotations

import ctypes
import json
from pathlib import Path

import pytest

from test_aot_tier_s1 import _compare, _need_cc
from typedpython import aot, aotcheck

PROGRAM = '''"""Doc."""
import sys

LIMIT = 3
NAMES = ["ann", "bob", "eve"]
WEIGHTS: list[float] = [0.5, -1.0, 2.5]  # trailing
PRIMES = [
    2, 3,
    5, LIMIT + 4,
]
FLAGS = [True, False]
SQUARES = [i * i for i in range(8) if i % 2 == 0]
ZEROS = [0] * LIMIT
EMPTY: list[str] = []
GRID = [[1, 2, 3], [4, 5, 6]]


class Box:
    n: int

    def __init__(self, n: int) -> None:
        """Docstring."""
        self.n = PRIMES[n]

    def name(self) -> str:
        return NAMES[self.n % len(NAMES)]


def first() -> str: return NAMES[0]


def total(xs: list[int]) -> int:
    t = 0
    for x in xs:
        t += x
    return t


def shadow(NAMES: list[str]) -> int:
    NAMES.append("z")
    return len(NAMES)


def local() -> int:
    PRIMES = [1]
    PRIMES.append(2)
    return len(PRIMES)


def rows() -> int:
    t = 0
    for r in GRID:
        t += r[0] * total(r)
    row = GRID[1]
    return t + row[2] + GRID[0][1] + len(GRID) + len(row)


def main() -> None:
    print(first(), NAMES, WEIGHTS, PRIMES, FLAGS, SQUARES, ZEROS, EMPTY, GRID)
    w = sum(WEIGHTS, 0.0)
    m = max(PRIMES)
    print(total(PRIMES), total(SQUARES), w, m, ",".join(NAMES), "bob" in NAMES)
    print(Box(1).name(), Box(3).n)
    more = NAMES + ["x"]
    down = sorted(NAMES, reverse=True)
    print(shadow(["q"]), local(), rows(), NAMES[-1], NAMES[1:], more, down)
    for i, n in enumerate(NAMES):
        print(i, n, f"{WEIGHTS[i]:.2f} {len(EMPTY)}")
    out = ["s"]
    out.extend(NAMES)
    alias = NAMES
    print(out, len(alias), [n.upper() for n in NAMES], NAMES.index("eve"))
    if EMPTY:
        print("no")
    acc = 0
    for i in range(100000):
        acc += PRIMES[i % 4] + ZEROS[i % 3]
    print(acc)
    try:
        print(PRIMES[9])
    except IndexError as e:
        print(e)


if __name__ == "__main__":
    main()
'''

SMALL = '''NAMES = ["a", "b"]
GRID = [[1, 2], [3, 4]]
class C:
    xs: list[str]
    def __init__(self, xs: list[str]) -> None:
        self.xs = xs
def add(xs: list[str]) -> None:
    xs.append("z")
def show(xs: list[str], n: int) -> None:
    print(xs[n])
    if n > 0:
        show(xs, n - 1)
def main() -> None:
    k = 0
    #1
if __name__ == "__main__":
    main()
'''

THREADS = '''import threading

TABLE = [3, 1, 4, 1, 5]


class Out:
    n: int

    def __init__(self) -> None:
        self.n = 0


def work(out: Out) -> None:
    t = 0
    for i in range(20000):
        t += TABLE[i % len(TABLE)]
    out.n = t


def main() -> None:
    a = Out()
    b = Out()
    x = threading.Thread(target=work, args=(a,))
    y = threading.Thread(target=work, args=(b,))
    x.start()
    y.start()
    x.join()
    y.join()
    print(a.n, b.n, TABLE)


if __name__ == "__main__":
    main()
'''


def test_a_program_prints_what_cpython_prints(tmp_path: Path):
    _compare(tmp_path, PROGRAM, [[]])


def test_threads_read_one_list(tmp_path: Path):
    _compare(tmp_path, THREADS, [[]])


def test_a_list_of_another_module(tmp_path: Path):
    (tmp_path / "words.py").write_text('WORDS = ["x", "y"]\n\n\ndef last() -> str:\n    return WORDS[-1]\n', encoding="utf-8")
    _compare(tmp_path, 'import words\nfrom words import WORDS as W\n\nN = [1, 2]\n\n\ndef main() -> None:\n'
             '    print(words.WORDS, W[0], words.last(), N[1])\n\n\nif __name__ == "__main__":\n    main()\n', [[]])


def test_reads_through_names_and_functions(tmp_path: Path):
    _compare(tmp_path, SMALL.replace("#1", """show(NAMES, 1)
    show(xs=NAMES, n=0)
    x = NAMES
    r = GRID[1]
    s = sorted(NAMES)
    s.append("c")
    print(x[1], r[0], s, NAMES, [n for n in NAMES if n != "a"])"""), [[]])


@pytest.mark.parametrize("text,says", [
    ('NAMES.append("c")', "`NAMES.append()` changes `NAMES`"),
    ('NAMES[0] = "c"', "stored to or deleted"),
    ("del NAMES[0]", "stored to or deleted"),
    ("add(NAMES)", "passed to `add`, which may change it (line 7)"),
    ("c = C(NAMES)", "stored to `self.xs`"),
    ('x = NAMES\n    x += ["q"]', "`x` is another name of"),
    ("GRID[0][1] = 5", "stored to or deleted"),
    ("for r in GRID:\n        r.append(1)", "`r.append()` changes `GRID`"),
    ("g = GRID[:]", "holds the rows"),
    ("t = [NAMES]", "is held by `[NAMES]`"),
    ("d = {1: NAMES}", "is held by"),
])
def test_a_program_that_may_change_a_list_is_refused(tmp_path: Path, text: str, says: str):
    path = tmp_path / "prog.py"
    path.write_text(SMALL.replace("#1", text), encoding="utf-8")
    with pytest.raises(aot.AotError) as e:
        aot.generate(path)
    assert any(f.rule == "aot/module-list" and says in f.message for f in e.value.findings), [str(f) for f in e.value.findings]
    assert aotcheck.check(path, front_end=False).blocking


@pytest.mark.parametrize("text,says", [
    ("A = [1, 2.0]", "one item type"),
    ("A = []", "no annotation"),
    ("A: list[float] = [1]", "converts nothing"),
    ("A = [i // 0 for i in range(3)]", "int arithmetic"),
    ("A = [k() for i in range(3)]", "int arithmetic"),
    ("A = [1]\nA = [2]", "bound more than once"),
    ("A = [1]\nB = len(A)", "outside a function"),
    ("A = [(1, 2)]", "not a constant expression"),
])
def test_a_value_that_is_not_one_of_constants_is_refused(tmp_path: Path, text: str, says: str):
    path = tmp_path / "prog.py"
    path.write_text(text + '\n\n\ndef main() -> None:\n    print(A[0])\n\n\nif __name__ == "__main__":\n    main()\n', encoding="utf-8")
    with pytest.raises(aot.AotError) as e:
        aot.generate(path)
    assert any(f.rule == "aot/module-list" and says in f.message for f in e.value.findings), [str(f) for f in e.value.findings]


def test_the_check_accepts_the_program(tmp_path: Path):
    path = tmp_path / "prog.py"
    path.write_text(PROGRAM, encoding="utf-8")
    report = aotcheck.check(path)
    assert not [f for f in report.findings if f.kind == "error"] and all(s.ready for s in report.functions), report.lines()
    assert not any("tplist" in x for x in report.lines())


def test_a_library_reads_a_list(tmp_path: Path):
    _need_cc()
    from typedpython.aot import library

    path = tmp_path / "lib.py"
    path.write_text("T = [10, 20, 30]\n\n\ndef at(i: int) -> int:\n    return T[i]\n", encoding="utf-8")
    files = library.build_library(path, tmp_path / "out", exports=["at"], prefix="q")
    assert [f["name"] for f in json.loads(files.description.read_text())["functions"]] == ["at"]
    at = ctypes.CDLL(str(files.library)).q_at
    at.argtypes, at.restype = [ctypes.c_int64, ctypes.POINTER(ctypes.c_int64)], ctypes.c_int
    out = ctypes.c_int64()
    assert [(at(i, ctypes.byref(out)), out.value) for i in (0, 2, 1)] == [(0, 10), (0, 30), (0, 20)]


SLOTS = '''import threading

lock = threading.Lock()
counts: list[int] = [0]
NAMES: list[str] = ["a", "b"]


def work(n: int) -> None:
    for _ in range(n):
        with lock:
            counts[0] += 1


def shown(i: int) -> str:
    return NAMES[i]


def main() -> None:
    t = threading.Thread(target=work, args=(50,))
    t.start()
    t.join()
    print(counts[0], shown(1))


if __name__ == "__main__":
    main()
'''


def test_a_program_the_threads_tier_took_is_left_as_it_is(tmp_path: Path):
    """`counts` changes: it is a parameter of the functions that use it, as before module-level lists were taken here."""
    from typedpython.aot import modlists
    p = tmp_path / "prog.py"
    p.write_text(SLOTS)
    assert modlists.join(p, None) is None
    _compare(tmp_path, SLOTS, [[]])


def test_a_read_only_list_beside_a_changing_one_in_a_threaded_program(tmp_path: Path):
    """The threads tier refuses a method that reads a slot: `NAMES`, only read, is taken here and `counts` stays with it."""
    source = SLOTS.replace("def shown(i: int) -> str:\n    return NAMES[i]\n",
                           "class Shown:\n    i: int\n\n    def __init__(self, i: int) -> None:\n        self.i = i\n\n"
                           "    def name(self) -> str:\n        return NAMES[self.i]\n").replace("shown(1)", "Shown(1).name()")
    _compare(tmp_path, source, [[]])
