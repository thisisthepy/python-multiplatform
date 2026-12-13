"""AOT mode, tier S2c (design 4.3.2): comprehensions, built without CPython and compared with CPython.

A list, set or dict comprehension that is the value of an assignment to a name or of a `return` is lowered as the loop
it means (typedpython/comprehensions.py): a hidden local per comprehension variable (Python 3 scoping: the enclosing
name of the same spelling is not touched), the accumulator built in place, the first iterable evaluated before
anything else, CPython's exceptions where CPython raises them. Agent proposal, not owner-confirmed.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from test_aot_tier_s1 import _compare, _write
from typedpython import aot


COMPS = """
import sys


def evens(xs: list[int]) -> list[int]:
    return [x * 2 for x in xs if x % 2 == 0]


def lengths(words: list[str]) -> dict[str, int]:
    out = {w: len(w) for w in words}
    return out


def main() -> None:
    words = sys.argv[1].split(",")
    x = "outer"
    lens = [len(x) for x in words]
    print(lens, x)
    upper = [w.upper() for w in words if w]
    pairs = [i * j for i in range(4) for j in range(i) if j != 1]
    halves: list[float] = [i / 2 for i in range(4)]
    counts = lengths(words)
    firsts = {w[0] for w in words if w}
    print(upper, pairs, halves, counts, len(firsts), "a" in firsts, "q" in firsts)
    doubled = [h * 2 for h in halves if h != 0.5]
    print(doubled)
    d = {"a": 1, "b": 2}
    inv = {v: k for k, v in d.items()}
    vals = [v + 1 for v in d.values()]
    four = [1, 2, 3, 4]
    e4 = evens(four)
    e0 = evens(lens)
    print(inv, vals, e4, e0)
    xs = [1, 2, 3]
    xs = [x + 10 for x in xs]
    print(xs)
    chars = [c for c in "h\\u00e9llo" if c != "l"]
    none = [c for c in ""]
    print(chars, none, len(none))
    nested = [a + b for a in words for b in words if a < b]
    print(nested)
    nums = [int(t) for t in sys.argv[2].split(",")]
    print(nums)
    q = [100 // n for n in nums]
    print(q)


if __name__ == "__main__":
    main()
"""


def test_list_set_and_dict_comprehensions_are_the_loops_they_mean(tmp_path: Path):
    """Filters, several `for` clauses, a tuple target over items(), a comprehension over its own target's old value,
    Python 3 scoping (the outer `x` stays "outer") and the exception of an element (ZeroDivisionError) as in CPython."""
    _compare(tmp_path, COMPS, [["a,bb,ccc", "1,2,5"], ["b", "5"], ["x,y", "3,0"]])


LOOPS = """
import sys


def weigh(words: list[str], nums: list[int]) -> int:
    t = 0
    for w, n in zip(words, nums):
        t += len(w) * n
    return t


def main() -> None:
    words = sys.argv[1].split(",")
    nums = [int(t) for t in sys.argv[2].split(",")]
    i = 99
    for i, w in enumerate(words):
        print(i, w)
    print(i)
    for i, w in enumerate(words, 1):
        if i == 2:
            continue
        print(i, w, end=";")
    print()
    for i, c in enumerate("h\u00e9!", -1):
        print(i, c)
    d = {"a": 1, "b": 2}
    for i, k in enumerate(d):
        print(i, k)
    for i, v in enumerate(d.values()):
        print(i, v)
    for i, (k, v) in enumerate(d.items()):
        for j, w in enumerate(words):
            print(i, k, v, j, w, end=";")
    print()
    for i, j in enumerate(range(3, 6)):
        print(i * j)
    for w, n in zip(words, nums):
        print(w * n)
    print(weigh(words, nums))
    for a, b, c in zip(words, nums, "xyz"):
        print(a, b, c)
    idx = [i * 10 for i, w in enumerate(words) if w]
    both = {w: n for w, n in zip(words, nums)}
    print(idx, both)
    grow = [1, 2]
    for x, y in zip(grow, nums):
        grow.append(x + y)
        print(x, y)
    print(grow)
    for i, n in enumerate(nums):
        if i > 5:
            break
        print(100 // n)


if __name__ == "__main__":
    main()
"""


def test_enumerate_and_zip_are_the_loops_they_mean(tmp_path: Path):
    """`for i, x in enumerate(it, start)` counts beside the loop over `it` (a list, a str, a dict, a view, a range), the
    counter left at its last value as in CPython; `for a, b in zip(xs, ys)` reads each list or str by index up to the
    shortest, the length read at every step (a list that grows in the loop is seen growing, as CPython's iterator sees
    it); both in a `for` statement and in a comprehension. Agent proposal, not owner-confirmed."""
    _compare(tmp_path, LOOPS, [["a,bb,ccc", "1,2,5"], ["b", "5,6"], ["x,y", "3,0"]])


REVERSED = """
import sys


def last_first(ws: list[str]) -> str:
    out = ""
    for w in reversed(ws):
        out += w
    return out


def main() -> None:
    words = sys.argv[1].split(",")
    nums = [int(t) for t in sys.argv[2].split(",")]
    for w in reversed(words):
        print(w)
    for c in reversed("h\u00e9!"):
        print(c, end="")
    print()
    print(last_first(words))
    back = [n * 2 for n in reversed(nums) if n != 2]
    print(back)
    for i, n in enumerate(reversed(nums)):
        print(i, n)
    for w, n in zip(words, nums):
        for c in reversed(w):
            print(c * n, end=";")
    print()
    shrink = [1, 2, 3, 4]
    for x in reversed(shrink):
        print(x)
        if x == 4:
            shrink.pop()
            shrink.pop()
    print(shrink)
    grow = [1, 2]
    for x in reversed(grow):
        grow.append(x)
    print(grow)
    for n in reversed(nums):
        print(10 // n)


if __name__ == "__main__":
    main()
"""


def test_reversed_is_the_loop_it_means(tmp_path: Path):
    """`for x in reversed(xs)` of a list or a str reads it by index from its end, the index checked against the length
    at every step as CPython's reversed list iterator checks it: a list that shrinks in the loop ends it early, one
    that grows is not seen growing. In a `for` statement, in a comprehension and inside enumerate(). Agent proposal,
    not owner-confirmed."""
    _compare(tmp_path, REVERSED, [["a,bb,ccc", "1,2,5"], ["b", "5,6"], ["x,y", "3,0"]])


RANGES = """
import sys


def main() -> None:
    n = int(sys.argv[1])
    r = range(n)
    s = range(2, n + 3, 3)
    t = range(n, -2, -2)
    print(r, s, t, len(r), len(s), len(t))
    print(f"{r}|{s!r}|{t} end", str(s), repr(t))
    for x in s:
        print(x, end=" ")
    print()
    total = 0
    for x in t:
        total += x
    print(total)
    k = 4
    print(k in s, 5 in s, 3 in t, 2 in t, -1 not in t, n in r, 0 in r)
    if r:
        print("r has", len(r))
    if not t:
        print("t is empty")
    print(bool(s), not r)
    sq = [x * x for x in s if x != 5]
    print(sq)
    for i, x in enumerate(t):
        print(i, x, end=";")
    print()
    r = range(1, n)
    print(r, len(r), 1 in r, bool(r))


if __name__ == "__main__":
    main()
"""


def test_a_range_object_is_its_bounds(tmp_path: Path):
    """`r = range(a, b, STEP)` (a constant step) is held as its start and stop: a `for` loop over it, len(), `in`, its
    truth and its repr (print, str, repr, an f-string) are CPython's, for a positive and a negative step and an empty
    range. Agent proposal, not owner-confirmed."""
    _compare(tmp_path, RANGES, [["5"], ["0"], ["1"], ["-3"]])


SUMS = """
import sys


def total(xs: list[int]) -> int:
    return sum(xs)


def has(ws: list[str]) -> bool:
    return any(ws)


def main() -> None:
    nums = [int(t) for t in sys.argv[1].split(",")]
    fl = [int(t) / 10 for t in sys.argv[1].split(",")]
    s = sum(nums)
    s2 = sum(nums, 100)
    s3 = sum(nums, start=-1)
    print(s, s2, s3, total(nums))
    f = sum(fl, 0.0)
    neg = sum(fl, -0.0)
    tiny = [0.1] * 10
    t = sum(tiny, 0.0)
    big = [1e100, 1.0, -1e100]
    b = sum(big, 0.0)
    huge = [1e308, 1e308, -1.0]
    h = sum(huge, 0.0)
    print(f, neg, t, t == 1.0, b, h)
    d = {"a": 1, "b": 2}
    sv = sum(d.values())
    sr = sum(range(5))
    print(sv, sr)
    w = sys.argv[2].split(",")
    a1 = any(nums)
    a2 = all(nums)
    a3 = any(w)
    a4 = all(w)
    e1 = any(range(0))
    e2 = all(range(0))
    print(a1, a2, a3, a4, e1, e2, has(w))
    q = sum(range(100 // nums[0]))
    print(q)


if __name__ == "__main__":
    main()
"""


def test_sum_any_and_all_of_an_iterable_are_the_loops_they_mean(tmp_path: Path):
    """`sum(it[, start])`, `any(it)` and `all(it)` bound to a name or returned are the loop each means over any
    iterable a `for` loop takes: an int sum as CPython adds ints, a float sum (a float start) with CPython's compensated
    summation (Neumaier, `cs_add` in Python/bltinmodule.c: `sum([1e100, 1.0, -1e100], 0.0)` is 1.0), any() and all()
    stopping at the first true or false item. Agent proposal, not owner-confirmed."""
    _compare(tmp_path, SUMS, [["1,2,5", "a,,b"], ["0", ""], ["-3,4", "x"]])


MINMAX = """
import sys


def lowest(xs: list[int]) -> int:
    return min(xs)


def main() -> None:
    words = sys.argv[2].split(",")
    a = max(words)
    b = min(words)
    print(a, b)
    d = {"x": 3, "y": -1}
    k = max(d)
    v = min(d.values())
    r = max(range(3, 10, 4))
    print(k, v, r)
    inf = 1e308 * 10.0
    first = [inf - inf, 1.0, 0.5]
    later = [1.0, inf - inf, 0.5]
    n1 = min(first)
    n2 = min(later)
    n3 = max(later)
    print(n1, n2, n3)
    fl = [int(t) / 4 for t in sys.argv[1].split(",") if t]
    nums = [int(t) for t in sys.argv[1].split(",") if t]
    m = max(nums)
    print(m, lowest(nums))
    c = min(fl)
    e = max(fl)
    print(c, e)


if __name__ == "__main__":
    main()
"""


def test_min_and_max_of_an_iterable_are_the_loops_they_mean(tmp_path: Path):
    """`min(it)` and `max(it)` bound to a name or returned keep the first item and replace it by an item that compares
    strictly smaller (larger), as CPython's min_max does: a NaN first stays, a NaN later is skipped; of an empty
    iterable CPython's ValueError ("max() iterable argument is empty"). Agent proposal, not owner-confirmed."""
    _compare(tmp_path, MINMAX, [["3,1,4", "b,a,c"], ["7", "z"], ["", "q"]])


SORTS = """
import sys


def lcg(x: int) -> int:
    return (x * 1103515245 + 12345) % 2147483648


def main() -> None:
    seed = int(sys.argv[1])
    n = int(sys.argv[2])
    xs = [0] * n
    for i in range(n):
        seed = lcg(seed)
        xs[i] = seed % 50
    ys = sorted(xs)
    zs = sorted(xs, reverse=True)
    print(ys)
    print(zs)
    inf = 1e308 * 10.0
    nan = inf - inf
    fl = [0.0] * n
    for i in range(n):
        seed = lcg(seed)
        k = seed % 20
        fl[i] = nan if k == 0 else k / 4 - 2
    fr = sorted(fl, reverse=True)
    fl.sort()
    print(fl)
    print(fr)
    runs = [0] * n
    for i in range(n):
        runs[i] = (i % 37) // 3 if (i // 37) % 2 == 0 else 20 - (i % 37) // 4
    runs.sort()
    print(runs)
    big = [v * 1000000000000000000 - 7 for v in xs]
    big.sort(reverse=True)
    if n > 0:
        print(big[0], big[n // 2], big[n - 1])
    words = sys.argv[3].split(",")
    words.sort(reverse=True)
    d = {"b": 1, "a": 2, "c": 0}
    ks = sorted(d)
    vs = sorted(d.values(), reverse=True)
    flag = n > 10
    ws = sorted(words, reverse=flag)
    print(words, ks, vs, ws)


if __name__ == "__main__":
    main()
"""


def test_sorted_and_list_sort_are_cpythons_listsort(tmp_path: Path):
    """`xs.sort(reverse=...)` of a list of int, float or str, and `sorted(it, reverse=...)` bound to a name or returned,
    are CPython's own listsort (Objects/listobject.c, ported in tp_aot.h: binary insertion, count_run with its
    reversal of equal runs, galloping, the powersort merge order), so where the NaN of a list of float end up is
    CPython's, for short lists and for lists long enough to merge and gallop. Agent proposal, not owner-confirmed."""
    _compare(tmp_path, SORTS, [["1", "0", "a"], ["7", "65", "b,a,c"], ["42", "700", "x,y,x,z"], ["5", "2000", "q"]])


def _rules(tmp_path: Path, source: str) -> set[tuple[str, str]]:
    with pytest.raises(aot.AotError) as raised:
        aot.generate(_write(tmp_path, source))
    return {(f.rule, f.message) for f in raised.value.findings}


MAIN = '\n\ndef main() -> None:\n    f()\n\n\nif __name__ == "__main__":\n    main()\n'


@pytest.mark.parametrize("body, reason", [
    # a name bound inside it (`:=`) leaks to the enclosing scope in CPython; `:=` is outside the AOT mode anyway
    ("    xs = [1, 2]\n    ys = [(y := x) for x in xs]\n    print(ys)\n", "NamedExpr"),
    # enumerate and zip are the iterable of a loop, unpacked into names
    ("    xs = [1, 2]\n    for t in enumerate(xs):\n        print(t)\n", "unpacked into"),
    ("    xs = [1, 2]\n    e = enumerate(xs)\n    print(e)\n", "enumerate"),
    ("    xs = [1, 2]\n    n = len(xs)\n    for i, x in enumerate(xs, n):\n        print(i, x)\n", "start"),
    ("    xs = [1, 2]\n    for a, b in zip(xs, xs, strict=True):\n        print(a, b)\n", "keyword"),
    ("    xs = [1, 2]\n    for a in zip(xs, xs):\n        print(a)\n", "unpacked into"),
    ("    d = {1: 2}\n    xs = [1, 2]\n    for a, b in zip(d, xs):\n        print(a, b)\n", "a list or a str"),
    ("    d = {1: 2}\n    xs = [1, 2]\n    ys = [a + b for a, b in zip(d, xs)]\n    print(ys)\n", "a dict or a set"),
    # reversed() is the iterable of a loop, of a list or a str name the loop does not rebind
    ("    d = {1: 2}\n    for k in reversed(d):\n        print(k)\n", "a list or a str"),
    ("    d = {1: 2}\n    ks = [k for k in reversed(d)]\n    print(ks)\n", "a dict or a set"),
    ("    xs = [1, 2]\n    r = reversed(xs)\n    print(r)\n", "reversed"),
    # an operand of zip() / reversed() is a list or a str, also when it is an expression
    ("    d = {1: 2}\n    xs = [1, 2]\n    for a, b in zip(xs, dict(d)):\n        print(a, b)\n", "a list or a str"),
    ("    xs = [1, 2]\n    for a, b in zip(xs, {x for x in xs}):\n        print(a, b)\n", "bind it to a name"),
    # a range parameter is not rebound; range(...) passed to one is of names and constants
    ("    print(g(range(3)))\n\n\ndef g(r: range) -> int:\n    r = range(2)\n    return len(r)\n", "bound again"),
    ("    xs = [1, 2]\n    print(g(range(len(xs))))\n\n\ndef g(r: range) -> int:\n    return len(r)\n", "bind the range"),
    # a range object is used by a loop, len(), `in`, its truth and its repr; its step is an int constant
    ("    r = range(3)\n    print(r[0:2])\n", "bind the slice to a name"),
    ("    m: list[list[float]] = [[1.0]]\n    print([1.0] in m)\n", "aot/identity"),
    ("    xs = [1, 2]\n    print(g(1), [x for x in xs])\n\n\ndef g(n: int) -> int:\n    print(n)\n    return n\n",
     "comprehension"),
    ("    xs = [1, 2]\n    ys = [x if x > 5 else min(z for z in xs if z > 9) for x in xs]\n    print(ys)\n",
     "a comprehension holds no comprehension"),
    ("    print(g(3))\n\n\ndef g(n: int) -> range:\n    return range(n)\n", "bind it to a name first"),
    ("    r = range(3)\n    r = 4\n    print(r)\n", "a range object"),
    ("    n = 2\n    r = range(0, 9, n)\n    print(len(r))\n", "step"),
    ("    r = range(1, 5, 0)\n    print(len(r))\n", "must not be zero"),
    # sum(), any(), all() of an iterable are bound to a name or returned; a float sum has a float start
    ("    xs = [1.5, 2.5]\n    s = sum(xs)\n    print(s)\n", "sum(xs, 0.0)"),
    ("    xs = ['a']\n    s = sum(xs)\n    print(s)\n", "sum() of"),
    ("    xs = [1.5, 2.5]\n    s: float = sum(xs)\n    print(s)\n", "sum(xs, 0.0)"),
    ("    xs = [1, 2]\n    s = any(xs, xs)\n    print(s)\n", "one argument"),
    # min() and max() of an iterable are bound to a name or returned; default= is a constant or a name
    # of the items' type
    ("    xs = [1, 2]\n    m = max(xs, default=None)\n    print(m)\n", "default"),
    ("    xs = [1, 2]\n    m = max(xs, default=len(xs))\n    print(m)\n", "default"),
    ("    xs = [1.5]\n    m = min(xs, default=0)\n    print(m)\n", "default"),
    # sorted() bound to a name or returned
    ("    xs = [1, 2]\n    ys = sorted(xs, reverse=len(xs) > 1)\n    print(ys)\n", "reverse"),
    # (found here: a comprehension over a list[float] was refused, and float() of a str reached the verifier; a str
    # is converted since tier S2c, what float() still does not take is refused by the front end)
    ("    w = b'1.5'\n    x = float(w)\n    print(x)\n", "float() of a bytes"),
])
def test_what_a_comprehension_cannot_do_yet_is_refused_with_the_reason(tmp_path: Path, body: str, reason: str):
    found = _rules(tmp_path, "def f() -> None:\n" + body + MAIN)
    assert any(reason in r or reason in m for r, m in found), found


BYTES = """
import sys


def tail(b: bytes, n: int) -> bytes:
    return b[len(b) - n:]


def strip_a(b: bytes) -> bytes:
    while b and b[0] == 97:
        b = b[1:]
    return b


def count_in(b: bytes, x: int) -> int:
    n = 0
    for c in b:
        if c == x:
            n += 1
    return n


def main() -> None:
    mode = sys.argv[1]
    text = sys.argv[2]
    raw = text.encode()
    print(raw, len(raw), repr(raw), str(raw))
    lit = b"a'b\\"\\t\\n\\r\\x00\\x1f\\x7f\\x80\\xff\\\\"
    print(lit, len(lit))
    print(b"it's", b'say "hi"', b"both ' and \\"")
    e = b""
    print(e, len(e), e == b"")
    u = "d\\u00e9j\\u00e0 \\u4e16 \\U0001F600".encode("utf-8")
    back = u.decode()
    print(u, len(u), back, u.decode("utf-8") == "d\\u00e9j\\u00e0 \\u4e16 \\U0001F600", len(back))
    print(raw[0] if raw else -1, raw[-1] if raw else -1, u[1], u[-1])
    print(u[1:3], u[::-1], u[::2], u[-3:], u[5:1:-1], raw[:0])
    cat = raw + b"|" + lit
    rep = b"ab" * 3
    rep2 = 2 * b"xy"
    zero = b"q" * -1
    print(cat, rep, rep2, zero)
    print(raw == text.encode(), raw != lit, b"abc" < b"abd", b"ab" < b"abc", b"\\xff" > b"a", b"b" >= b"b",
          b"a" <= b"")
    print(b"bc" in b"abcd", b"x" not in b"abcd", b"" in e, 98 in b"abc", 0 in lit, 255 not in lit)
    codes = [c for c in u]
    print(codes, count_in(raw, 97), tail(u, 4), strip_a(b"aaab"), strip_a(b"aaa"))
    total = sum(raw)
    hi = max(u)
    print(total, hi)
    print(bytes(3), bytes(0), bytes([104, 105, 0, 255]), bytes(codes) == u)
    print(f"{raw} {lit!r} {u}")
    s = b"loop"
    while s:
        s = s[1:]
        print(s)
    if mode == "encode":
        bad = "x" + chr(0xDC80) + "y"
        print(bad.encode())
    if mode == "encode2":
        bad2 = "ab" + chr(0xD800) + chr(0xDFFF) + "c"
        print(bad2.encode("utf-8"))
    if mode == "start":
        print(b"ab\\x80c".decode())
    if mode == "cont":
        print(b"a\\xe2\\x28\\xa1".decode())
    if mode == "cont3":
        print(b"\\xf0\\x9f\\x98(".decode())
    if mode == "end":
        print(b"ok\\xe4\\xb8".decode())
    if mode == "surrogate":
        print(b"\\xed\\xa0\\x80".decode())
    if mode == "index":
        print(raw[len(raw)])
    if mode == "range":
        print(bytes([1, 256]))
    if mode == "negative":
        print(bytes(-len(raw)))
    if mode == "contains":
        print(300 in raw)


if __name__ == "__main__":
    main()
"""


def test_bytes_are_cpythons_immutable_byte_arrays(tmp_path: Path):
    """`bytes` (design 4.3.2, S2c): literals with CPython's escapes in repr, `str.encode()` and `bytes.decode()`
    (strict UTF-8, each of CPython's UnicodeEncodeError and UnicodeDecodeError messages: invalid start byte, invalid
    continuation byte after one and after three bytes, unexpected end of data, an encoded surrogate), len, indexing
    (an int), slicing, `+`, `*`, comparisons, `in` (a bytes or an int), iteration (ints, also in a comprehension, sum()
    and max()), `bytes(n)` and `bytes(list[int])`, a parameter the function rebinds, as CPython. Agent proposal, not
    owner-confirmed."""
    _compare(tmp_path, BYTES, [["ok", "héllo w"], ["ok", ""], ["encode", "x"], ["encode2", "y"],
                               ["start", "a"], ["cont", "a"], ["cont3", "a"], ["end", "a"], ["surrogate", "a"],
                               ["index", "abc"], ["range", "a"], ["negative", "ab"], ["contains", "a"]])


@pytest.mark.parametrize("body, reason", [
    # bytes stay out of containers, fields and the library boundary in this step
    ("    d: dict[tuple[bytes, int], int] = {(b'a', 1): 1}\n    print(len(d))\n", "bytes"),
    # bytes and str never compare equal in CPython; an AOT program does not compile the comparison
    ("    b = b'a'\n    print(b == 'a')\n", "bytes"),
    # only strict UTF-8
    ("    b = b'a'\n    print(b.decode('latin-1'))\n", "utf-8"),
    ("    s = 'a'\n    print(s.encode(errors='ignore'))\n", "errors"),
    ("    b = b'a'\n    print(b.hex())\n", "hex"),
    ("    print(bytes('a', 'utf-8'))\n", "bytes("),
    ("    print(b'%d' % 1)\n", "%"),
])
def test_what_bytes_cannot_do_yet_is_refused_with_the_reason(tmp_path: Path, body: str, reason: str):
    found = _rules(tmp_path, "def f() -> None:\n" + body + MAIN)
    assert any(reason in r or reason in m for r, m in found), found


FSTRING_REPR = """
import sys


def words() -> list[str]:
    return sys.argv[1].split(",")


def main() -> None:
    d = {"k": len(sys.argv)}
    s = f"{d!r}|{words()!r}|{d}|{words()}"
    print(s)
    print(f"{d!r} {words()!r}")


if __name__ == "__main__":
    main()
"""


def test_an_fstring_repr_conversion_of_a_dict_or_list_value_is_one_repr(tmp_path: Path):
    """`{d!r}` of a dict and `{f()!r}` of a list a call returns are the repr, as `{d}` is (found while adding bytes:
    the repr text was given to repr() again, so it printed quoted)."""
    _compare(tmp_path, FSTRING_REPR, [["a,b"], ["x"]])


MINMAX_DEFAULT = """
import sys


def lowest(xs: list[int], d: int) -> int:
    return min(xs, default=d)


def main() -> None:
    xs = [int(t) for t in sys.argv[1].split(",") if t]
    ws = [w for w in sys.argv[2].split(",") if w]
    fl = [x / 2 for x in xs]
    a = min(xs, default=-1)
    b = max(xs, default=99)
    c = max(ws, default="none")
    e = min(fl, default=0.5)
    none: list[int] = []
    print(a, b, c, e, lowest(xs, 7), lowest(none, 7))


if __name__ == "__main__":
    main()
"""


def test_min_and_max_with_a_default_give_it_for_an_empty_iterable(tmp_path: Path):
    """`min(it, default=d)` / `max(it, default=d)` (design 4.3.2, S2c): the loop of min(it), and `d` instead of the
    ValueError when the iterable is empty; `d` a constant or a name of the items' type. Agent proposal, not
    owner-confirmed."""
    _compare(tmp_path, MINMAX_DEFAULT, [["3,1,4", "b,a,c"], ["", ""], ["7", "z"]])


KEYED = """
import sys


class P:
    name: str
    age: int

    def __init__(self, name: str, age: int) -> None:
        self.name = name
        self.age = age


def lcg(x: int) -> int:
    return (x * 1103515245 + 12345) % 2147483648


def mod7(x: int) -> int:
    return x % 7


def tail(w: str) -> str:
    return w[1:]


def by_tail(words: list[str]) -> list[str]:
    return sorted(words, key=tail)


def main() -> None:
    seed = int(sys.argv[1])
    n = int(sys.argv[2])
    xs = [0] * n
    for i in range(n):
        seed = lcg(seed)
        xs[i] = seed % 50
    a = sorted(xs, key=mod7)
    b = sorted(xs, key=lambda v: -v, reverse=True)
    k = 3
    many = n > 100
    c = sorted(xs, key=lambda v: v % k, reverse=many)
    print(a)
    print(b)
    print(c)
    inf = 1e308 * 10.0
    nan = inf - inf
    fl = [0.0] * n
    for i in range(n):
        seed = lcg(seed)
        j = seed % 20
        fl[i] = nan if j == 0 else j / 4 - 2
    fa = sorted(fl, key=abs)
    fl.sort(key=lambda v: v * v, reverse=True)
    print(fa)
    print(fl)
    big = [v * 1000000000000000000 - 7 for v in xs]
    big.sort(key=lambda v: v % 1000000000000000003)
    if n > 0:
        print(big[0], big[n // 2], big[n - 1])
    keyed = sorted(xs, key=lambda v: v * 1000000000000000000 % 997)
    print(keyed)
    words = sys.argv[3].split(",")
    w1 = sorted(words, key=len)
    w2 = by_tail(words)
    words.sort(key=tail, reverse=True)
    print(w1, w2, words)
    d = {"bb": 1, "a": 2, "ccc": 0}
    byval = sorted(d, key=lambda s: d[s])
    print(byval)
    pairs: list[tuple[int, str]] = []
    for x in xs:
        pairs.append((x % 5, str(x)))
    pairs.sort(key=lambda p: p[1])
    print(pairs)
    sp = sorted(pairs, key=lambda p: p[0], reverse=True)
    print(sp)
    lo = min(words, key=len, default="none")
    hi = max(xs, key=mod7, default=-1)
    first = min(xs, key=lambda v: v % 4, default=-1)
    fm = max(fl, key=lambda v: v * v, default=0.0)
    print(lo, hi, first, fm)
    ps = [P("a", 3), P("b", 5), P("c", 5), P("d", 1)]
    srt = sorted(ps, key=lambda p: p.age, reverse=True)
    for p in srt:
        print(p.name, p.age)


if __name__ == "__main__":
    main()
"""


def test_a_key_function_sorts_and_compares_by_its_keys(tmp_path: Path):
    """`sorted(it, key=k)`, `xs.sort(key=k)`, `min(it, key=k)` and `max(it, key=k)` (design 4.3.2, S2c), `k` the name
    of a function or a one-parameter lambda: the keys are computed once per item, left to right, after the list is
    built (sort) or as each item is read (min, max), and CPython's listsort orders the (key, position) pairs, so equal
    keys keep their order and reverse=True keeps it too, NaN keys end up where CPython puts them, and every list of a
    list of tuples moves together. Agent proposal, not owner-confirmed."""
    _compare(tmp_path, KEYED, [["1", "0", "a"], ["7", "65", "bb,a,ccc,dd"], ["42", "700", "xy,yx,x,zz,az"],
                               ["5", "2000", "q"]])


KEY_RAISES = """
import sys


def main() -> None:
    xs = [int(t) for t in sys.argv[1].split(",")]
    ys = sorted(xs, key=lambda v: 100 // v)
    print(ys)
    xs.sort(key=lambda v: 60 // (v - 1))
    print(xs)


if __name__ == "__main__":
    main()
"""


def test_a_key_that_raises_leaves_the_list_as_it_was(tmp_path: Path):
    """A key function that raises stops the sort before any item moved, with CPython's exception. Agent proposal, not
    owner-confirmed."""
    _compare(tmp_path, KEY_RAISES, [["3,1,2"], ["3,0,2"], ["3,1,2,5"]])


@pytest.mark.parametrize("body, reason", [
    # the key is the name of a function or a one-parameter lambda
    ("    xs = [1, 2]\n    ys = sorted(xs, key=str.lower)\n    print(ys)\n", "key="),
    ("    xs = [1, 2]\n    ys = sorted(xs, key=lambda a, b=1: a)\n    print(ys)\n", "one parameter"),
    ("    xs = [1, 2]\n    ys = sorted(xs, key=lambda a: [a for a in xs])\n    print(ys)\n", "lambda"),
    # the keys are int, float or str
    ("    xs = [1, 2]\n    ys = sorted(xs, key=lambda v: (v, v / 2))\n    print(ys)\n", "float"),
    ("    xs = [1, 2]\n    m = min(xs, key=lambda v: (v, v))\n    print(m)\n", "tuple key"),
    ("    xs = [1, 2]\n    ys = sorted(xs, key=lambda v: (v * 0.5, v))\n    print(ys)\n", "key"),
    # list.sort(key=...): CPython shows the key an empty list, which an item or a list name could reach
    ("    xs = [1, 2]\n    zs = xs\n    xs.sort(key=lambda v: len(zs))\n    print(xs)\n", "empty"),
    # min() / max() with a key, of items that have no placeholder
    ("    xs = [[1], [2]]\n    m = min(xs, key=len)\n    print(m)\n", "min()"),
])
def test_what_a_key_cannot_do_yet_is_refused_with_the_reason(tmp_path: Path, body: str, reason: str):
    found = _rules(tmp_path, "def f() -> None:\n" + body + MAIN)
    assert any(reason in r or reason in m for r, m in found), found


ZIP_EXPRS = """
import sys


def doubled(xs: list[int]) -> list[int]:
    print("doubled", len(xs))
    return [x * 2 for x in xs]


def main() -> None:
    xs = [int(t) for t in sys.argv[1].split(",")]
    word = sys.argv[2]
    for a, b in zip(xs, xs[1:]):
        print(a, b)
    for a, c, d in zip(doubled(xs), word.upper(), xs[::-1]):
        print(a, c, d)
    for x in reversed(xs[1:]):
        print(x)
    for c in reversed(word * 2):
        print(c)
    for i, x in enumerate(reversed(doubled(xs))):
        print(i, x)
    ys = [7, 8]
    for a, b in zip(xs, ys):
        ys = [a]
        xs = xs[1:]
        print(a, b, ys, len(xs))
    for x in reversed(ys):
        ys = [x, x]
        print(x, ys)
    pairs = [a * b for a, b in zip(xs, doubled(xs))]
    print(pairs)


if __name__ == "__main__":
    main()
"""


def test_zip_and_reversed_of_any_list_or_str_expression(tmp_path: Path):
    """An operand of zip() or reversed() may be any expression whose value is a list or a str (a slice, a call, a
    comprehension, a sum): the operands are evaluated left to right before the loop, as CPython evaluates zip()'s
    arguments, and held in hidden locals; a name the loop rebinds is held the same way, since CPython's zip and
    reversed keep the object they were given. Agent proposal, not owner-confirmed."""
    _compare(tmp_path, ZIP_EXPRS, [["1", "a"], ["3,1,2", "xyz"], ["5,4,3,2,1", ""]])


ZIP_RANGES = """
import sys


def main() -> None:
    xs = [int(t) for t in sys.argv[1].split(",")]
    n = len(xs)
    for i, x in zip(range(n), xs):
        print(i, x)
    r = range(10, 0, -3)
    for a, b in zip(r, xs):
        print(a, b)
    for k in reversed(range(1, n * 2, 2)):
        print(k)
    for k in reversed(r):
        print(k)
    sq = [i * x for i, x in zip(range(5, -5, -1), xs)]
    print(sq, len(r))
    big = range(n, n * 10 ** 20, 7)
    print(r[0], r[-1], r[1], r[len(r) - 1], big[n], big[-n])
    k = int(sys.argv[2])
    print(r[k - 1])
    print(r[k])


if __name__ == "__main__":
    main()
"""


def test_a_range_is_an_operand_of_zip_and_reversed(tmp_path: Path):
    """`r[i]` of a range object is start + position * step, a negative i counted from the end and one outside CPython's
    IndexError("range object index out of range"). A range, given as range(...) or as a name bound to one, is an operand of zip() and reversed() (in a loop and in
    a comprehension): its item at a position the loop reads is start + position * step, so no list is made. Agent
    proposal, not owner-confirmed."""
    _compare(tmp_path, ZIP_RANGES, [["1", "0"], ["4,5,6", "-4"], ["9,8,7,6,5,4,3", "4"], ["2", "-5"]])


RANGE_ARGS = """
import sys


def total(r: range) -> int:
    t = 0
    for x in r:
        t = t + x
    return t


def describe(r: range, k: int) -> str:
    inside = k in r
    if r:
        return f"{r} len={len(r)} first={r[0]} last={r[-1]} has {k}: {inside} sum={total(r)}"
    return f"{r} empty, has {k}: {inside}"


def pairs(r: range, xs: list[int]) -> list[int]:
    back = [v for v in reversed(r)]
    print(back)
    return [i * x for i, x in zip(r, xs)]


def main() -> None:
    a = int(sys.argv[1])
    b = int(sys.argv[2])
    k = int(sys.argv[3])
    r = range(a, b, 3)
    print(describe(r, k))
    print(describe(range(b, a, -2), k))
    print(describe(range(a, b), k))
    print(describe(range(b), k))
    xs = [1, 2, 3]
    ps = pairs(range(a, b, 2), xs)
    print(ps)
    print(total(r), total(range(a)))


if __name__ == "__main__":
    main()
"""


def test_a_range_object_is_passed_to_a_function(tmp_path: Path):
    """A parameter annotated `range` takes a range object: a name bound to one, or `range(...)` of names and
    constants. The callee reads it by its start, stop, step and length (its step is not a constant there): a `for`
    loop, len(), `in`, an index, zip() / reversed(), its truth, its repr, and passing it on. Agent proposal, not
    owner-confirmed."""
    _compare(tmp_path, RANGE_ARGS, [["0", "10", "3"], ["5", "1", "4"], ["-7", "8", "-1"], ["3", "3", "3"]])


TUPLE_KEYS = """
import sys


def main() -> None:
    xs = [int(t) for t in sys.argv[1].split(",")]
    words = sys.argv[2].split(",")
    a = sorted(xs, key=lambda v: (v % 3, -v))
    b = sorted(words, key=lambda w: (len(w), w), reverse=True)
    print(a, b)
    pairs: list[tuple[int, str]] = []
    for x in xs:
        pairs.append((x % 2, str(x % 4)))
    pairs.sort(key=lambda p: (p[1], p[0]))
    print(pairs)
    big = [v * 1000000000000000000 for v in xs]
    big.sort(key=lambda v: (v % 7, v // 3), reverse=True)
    print(big)
    xs.sort(key=lambda v: (str(v)[-1:], v % 2, v))
    print(xs)


if __name__ == "__main__":
    main()
"""


def test_a_tuple_key_sorts_lexicographically(tmp_path: Path):
    """A key whose value is a tuple of int and str (design 4.3.2, S2c) sorts as CPython compares tuples: element by
    element, the first unequal element decides, equal keys keep their order (also with reverse=True). A float element
    is refused (NaN breaks tuple comparison's equality step), as is a tuple key of min() / max(). Agent proposal, not
    owner-confirmed."""
    _compare(tmp_path, TUPLE_KEYS, [["1", "a"], ["7,3,10,4,13,1,22", "bb,a,ccc,ab,b"], ["5,5,5,2,8", "x"]])


GENS = """
import sys


def noisy(x: int) -> int:
    print("item", x)
    return x


def total(xs: list[int]) -> int:
    return sum(x for x in xs)


def main() -> None:
    xs = [int(t) for t in sys.argv[1].split(",")]
    s = sum(x * 2 for x in xs if x != 3)
    f = sum((x / 2 for x in xs), 0.0)
    a = any(noisy(x) > 2 for x in xs)
    b = all(noisy(x) < 4 for x in xs)
    print(s, f, a, b, total(xs))
    m = min(x * x for x in xs)
    n = max((x - 1 for x in xs if x > 100), default=-1)
    q = sum(i * j for i in range(3) for j in xs)
    w = sorted(str(x) for x in xs)
    print(m, n, q, w)
    o = sorted((noisy(x) for x in xs), key=lambda v: -v)
    print(o)
    p = min((noisy(x) for x in xs), key=lambda v: noisy(v) % 3)
    print(p)
    e = max(noisy(x) for x in xs if x > 1000)
    print(e)


if __name__ == "__main__":
    main()
"""


def test_a_generator_expression_argument_is_the_loop_it_means(tmp_path: Path):
    """A generator expression that is the argument of sum(), any(), all(), min(), max() or sorted() bound to a name or
    returned (leader, 2026-11-28: accepted, laziness and the short-circuit kept): its first iterable is evaluated
    first, then each item is computed when the call takes it, so any() and all() stop computing at the first true
    (false) item, min() / max() take each key right after its item, and sorted() computes every item before any key;
    an empty one still raises CPython's ValueError. Agent proposal, not owner-confirmed."""
    _compare(tmp_path, GENS, [["1,5,3,2"], ["4"], ["2,2,9,1,0"]])


@pytest.mark.parametrize("body, reason", [
    # a generator expression is accepted only as the argument of such a call bound to a name or returned
    ("    xs = [1, 2]\n    g = (x for x in xs)\n    print(g)\n", "generator"),
    # CPython evaluates the iterable before the start
    ("    xs = [1, 2]\n    s = sum(list(xs), len(xs))\n    print(s)\n", "start"),
])
def test_what_a_generator_argument_cannot_do_yet_is_refused_with_the_reason(tmp_path: Path, body: str, reason: str):
    found = _rules(tmp_path, "def f() -> None:\n" + body + MAIN)
    assert any(reason in r or reason in m for r, m in found), found


LIST_SUMS = """
import sys


def doubled(xs: list[int]) -> list[int]:
    print("doubled", len(xs))
    return [x * 2 for x in xs]


def words(n: int) -> list[str]:
    print("words", n)
    return ["w" + str(i) for i in range(n)]


def main() -> None:
    xs = [int(t) for t in sys.argv[1].split(",")]
    fs = [x * 0.5 for x in xs]
    a = xs + [9]
    b = [0] + xs + doubled(xs)
    c = xs[1:] + xs[:1]
    d = fs + [0.5] + fs[::-1]
    e = words(len(xs)) + ["end"] + words(1)
    print(a, b, c, d, e)
    for x, y in zip(xs + [100], b):
        print(x, y)
    for w in reversed(e + ["z"]):
        print(w)


if __name__ == "__main__":
    main()
"""


def test_a_sum_of_list_expressions(tmp_path: Path):
    """`a + b` of lists where an operand is any list expression (a display, a slice, a call, another sum): each operand
    is evaluated left to right into a hidden local, then the two are concatenated, as CPython evaluates them. Agent
    proposal, not owner-confirmed."""
    _compare(tmp_path, LIST_SUMS, [["1"], ["3,1,2"], ["5,4,3,2,1"]])


RANGE_LISTS = """
import sys


def main() -> None:
    n = int(sys.argv[1])
    a = list(range(2, n, 3))
    b = list(range(n, -n, -2))
    r = range(1, n + 1)
    c = list(r)
    s = range(n, 0, -3)
    d = list(s)
    d.append(99)
    print(a, b, c, d, len(c))
    big = n * 10 ** 19
    e = list(range(big, big + 3 * n, 7))
    print(e)


if __name__ == "__main__":
    main()
"""


def test_list_of_a_range(tmp_path: Path):
    """`list(range(a, b, c))` and `list(r)` of a range object: a new list of the range's items. Agent proposal, not
    owner-confirmed."""
    _compare(tmp_path, RANGE_LISTS, [["0"], ["1"], ["7"], ["-3"]])


RANGE_SLICES = """
import sys


def main() -> None:
    n = int(sys.argv[1])
    i = int(sys.argv[2])
    j = int(sys.argv[3])
    r = range(1, n, 3)
    s = r[i:j]
    ls = list(s)
    print(s, len(s), ls)
    t = r[::-1]
    lt = list(t)
    print(t, len(t), lt)
    u = r[j:i:-2]
    lu = list(u)
    print(u, len(u), lu)
    v = r[i:]
    w = v[:j]
    lw = list(w)
    print(v, w, lw)
    q = range(n, -n, -4)
    p = q[1::2]
    lp = list(p)
    print(p, lp)
    for x in r[i:j]:
        print(x)


if __name__ == "__main__":
    main()
"""


def test_a_slice_of_a_range(tmp_path: Path):
    """`r[i:j:k]` of a range object with an int constant k: the range CPython makes (bounds clamped as
    slice.indices clamps them, then start + bound * step). Agent proposal, not owner-confirmed."""
    _compare(tmp_path, RANGE_SLICES, [["10", "1", "3"], ["20", "-2", "100"], ["0", "0", "0"], ["17", "-100", "-1"],
                                      ["9", "5", "2"]])


RANGE_RETURNS = """
import sys


def evens(n: int) -> range:
    return range(0, n, 2)


def down(n: int) -> range:
    r = range(n, 0, -3)
    return r


def pick(r: range, back: bool) -> range:
    if back:
        return down(len(r))
    return r


def upto(n: int) -> range:
    print("upto", n)
    return range(n)


def main() -> None:
    n = int(sys.argv[1])
    e = evens(n)
    d = down(n)
    print(e, len(e), d, len(d), 4 in e, 3 in d)
    p = pick(e, n > 5)
    lp = list(p)
    print(p, lp, bool(p))
    for x in upto(n):
        print(x)
    s = pick(d, True)
    print(s, len(s), s[0] if s else -1)


if __name__ == "__main__":
    main()
"""


def test_a_range_returned_from_a_function(tmp_path: Path):
    """A function annotated `-> range` returns a range object: its start, stop and step, which the caller binds
    to a name (or loops over) as a range of a step known only at run time. Agent proposal, not owner-confirmed."""
    _compare(tmp_path, RANGE_RETURNS, [["0"], ["4"], ["9"], ["-2"]])


ZIP_COMPS = """
import sys


def main() -> None:
    xs = [int(t) for t in sys.argv[1].split(",")]
    word = sys.argv[2]
    for a, b in zip([x * 2 for x in xs if x > 1], xs):
        print(a, b)
    for c in reversed([w.upper() for w in word]):
        print(c)
    for i, (a, c) in enumerate(zip(xs, [str(x) + "!" for x in xs])):
        print(i, a, c)
    for y in reversed([x for x in xs if x % 2 == 0]):
        xs = [y]
        print(y, xs)


if __name__ == "__main__":
    main()
"""


def test_a_comprehension_is_an_operand_of_zip_and_reversed(tmp_path: Path):
    """A list comprehension as an operand of zip() or reversed() in a `for` header: built before the loop into a
    hidden name, as CPython evaluates the call's arguments, each variable typed at a load of it. Agent proposal, not
    owner-confirmed."""
    _compare(tmp_path, ZIP_COMPS, [["1", "a"], ["3,1,2,4", "xyz"], ["5,4", ""]])


INNER_COMPS = """
import sys


def main() -> None:
    xs = [int(t) for t in sys.argv[1].split(",")]
    word = sys.argv[2]
    a = [p + q for p, q in zip(xs, [y * 10 for y in xs if y > 1])]
    b = [c + "." for c in reversed([w.upper() for w in word])]
    d = [v * 2 for v in [x + 1 for x in xs]]
    e = sum(i * v for i, v in enumerate([x * x for x in xs]))
    f = [str(i) + s for i, s in enumerate([w + w for w in word])]
    print(a, b, d, e, f)


if __name__ == "__main__":
    main()
"""


def test_a_comprehension_in_the_first_iterable_of_a_comprehension(tmp_path: Path):
    """A list comprehension that is the first iterable of a comprehension, or an operand of its zip() / reversed() /
    enumerate(): built first into a hidden name, as CPython evaluates the first iterable in the enclosing scope before
    the comprehension runs. Agent proposal, not owner-confirmed."""
    _compare(tmp_path, INNER_COMPS, [["1", "a"], ["3,1,2,4", "xyz"], ["5,4", ""]])


INNER_SET_DICT = """
import sys


def main() -> None:
    xs = [int(t) for t in sys.argv[1].split(",")]
    b = [k + v for k, v in {x: x * x for x in xs}.items()]
    c = [k for k in {x: 1 for x in xs if x > 1}]
    d = sum(v for v in {x % 4: x for x in xs})
    e = [str(i) + ":" + str(k) for i, k in enumerate({x * 10: x for x in xs})]
    print(b, c, d, e)


if __name__ == "__main__":
    main()
"""


def test_a_dict_comprehension_in_the_first_iterable(tmp_path: Path):
    """A dict comprehension that is the first iterable of a comprehension (or the receiver of its `.items()`,
    or under its enumerate()): built first into a hidden name, as CPython evaluates the first iterable in the enclosing
    scope. Agent proposal, not owner-confirmed."""
    _compare(tmp_path, INNER_SET_DICT, [["1"], ["3,1,2,4,3"], ["5,4,9"]])


NESTED_COMPS = """
import sys


def main() -> None:
    xs = [int(t) for t in sys.argv[1].split(",")]
    a: list[int] = [sum(v * x for v in xs) for x in xs]
    b = [x + y for x in xs for y in [z for z in xs if z > x]]
    c = [len([z for z in xs if z < x]) for x in xs]
    d = [max(z * x for z in xs) for x in xs if x > 1]
    e: int = sum(1 if any(z == x + 1 for z in xs) else 0 for x in xs)
    f = [str(x) + ":" + str(sorted(z % x for z in xs)[0]) for x in xs if x > 0]
    print(a, b, c, d, e, f)


if __name__ == "__main__":
    main()
"""


def test_a_comprehension_in_the_element_or_a_later_clause(tmp_path: Path):
    """A comprehension, or a sum() / any() / all() / min() / max() / sorted() of a generator, in the element of a
    comprehension or in the iterable of a later clause: built anew at each pass of the outer loop, just before the
    statement that reads it, as CPython evaluates it there. Agent proposal, not owner-confirmed."""
    _compare(tmp_path, NESTED_COMPS, [["1"], ["3,1,2,4"], ["5,4,9,2"]])


SUM_LITERALS = """
import sys


def main() -> None:
    xs = [int(t) for t in sys.argv[1].split(",")]
    a = [sum(v * x for v in xs) for x in xs]
    b = sum(xs)
    c = [sum(xs) + i for i in range(len(xs))]
    d = {x: sum(v for v in xs if v < x) for x in xs}
    print(a, b, c, d)


if __name__ == "__main__":
    main()
"""


def test_the_type_pyrefly_gives_a_sum_is_an_int(tmp_path: Path):
    """Pyrefly types an int sum() as `Literal[0] | int` (its overload for an empty iterable); a union of int literals
    and int is the type int, so the lists and dicts holding sums need no annotation. Agent proposal, not
    owner-confirmed."""
    _compare(tmp_path, SUM_LITERALS, [["1"], ["3,1,2,4"], ["5,4,9,2"]])


BOOL_SUMS = """
import sys


def main() -> None:
    xs = [int(t) for t in sys.argv[1].split(",")]
    a = sum(x > 2 for x in xs)
    b = sum(x % 2 == 0 for x in xs)
    c = [sum(z > x for z in xs) for x in xs]
    t = True
    d = t + t
    e = t * 3 - (xs[0] > 1)
    f = t / 2
    g = 1.5 + (len(xs) > 2)
    print(a, b, c, d, e, f, g)


if __name__ == "__main__":
    main()
"""


def test_a_sum_of_bools_and_arithmetic_on_bool(tmp_path: Path):
    """A bool is an int in arithmetic (True + True == 2): sum() of bools counts the true ones, and `+ - * / // % **`
    with a bool operand computes with 0 or 1. Agent proposal, not owner-confirmed."""
    _compare(tmp_path, BOOL_SUMS, [["1"], ["3,1,2,4"], ["5,4,9,2"]])


SLICE_LOOPS = """
import sys


def main() -> None:
    xs = [int(t) for t in sys.argv[1].split(",")]
    i = int(sys.argv[2])
    fs = [x * 0.5 for x in xs]
    ws = [str(x) for x in xs]
    for v in xs[:i]:
        print(v)
    for f in fs[i::-1]:
        print(f)
    for w in ws[1:]:
        ws.append(w)
        print(w, len(ws))
    for v in xs[::2]:
        xs = [v]
        print(v, xs)
    total = 0
    for x in fs[:]:
        total += 1
    print(total)


if __name__ == "__main__":
    main()
"""


def test_a_loop_over_a_slice_of_a_list(tmp_path: Path):
    """`for v in xs[i:j:k]` of a list: the slice is a new list made before the loop, so a loop that changes or
    rebinds `xs` does not see it change. Agent proposal, not owner-confirmed."""
    _compare(tmp_path, SLICE_LOOPS, [["1", "0"], ["3,1,2,4", "2"], ["5,4,9,2", "-1"], ["7", "9"]])


BOOL_LISTS = """
import sys


def flags_of(xs: list[int]) -> list[bool]:
    return [x > 2 for x in xs]


def count(bs: list[bool]) -> int:
    n = 0
    for b in bs:
        if b:
            n += 1
    return n


def main() -> None:
    xs = [int(t) for t in sys.argv[1].split(",")]
    bs = flags_of(xs)
    n = sum(bs)
    print(bs, len(bs), count(bs), n)
    bs.append(True)
    bs[0] = not bs[0]
    print(bs, bs[0], bs[-1], True in bs, bs.count(False))
    cs: list[bool] = [False] * 3
    cs[1] = len(xs) > 1
    ds = cs + bs
    y = any(cs)
    z = all(cs)
    print(cs, ds, y, z)
    bs.sort()
    print(bs, str(bs[0]))


if __name__ == "__main__":
    main()
"""


def test_a_list_of_bools(tmp_path: Path):
    """`list[bool]`: a list whose items are True and False, printed as such; they count as 1 and 0 where CPython
    counts them (sum(), sort()). Agent proposal, not owner-confirmed."""
    _compare(tmp_path, BOOL_LISTS, [["1"], ["3,1,2,4"], ["5,4,9,2"]])


def test_a_library_refuses_a_list_of_bools(tmp_path: Path):
    """A library's C ABI carries no list[bool] yet: refused naming the reason, not lost at the boundary. Agent
    proposal, not owner-confirmed."""
    from typedpython.aot import program
    src = tmp_path / "m.py"
    src.write_text("def f(bs: list[bool]) -> int:\n    return len(bs)\n")
    found = program.analyze(src, library=True).findings
    assert any(f.rule == "aot/type" and "list[bool]" in f.message for f in found), found


VAR_STEP_SLICES = """
import sys


def make(a: int, b: int) -> range:
    return range(a, b, -3 if a > b else 2)


def show(r: range, i: int, j: int) -> int:
    s = r[i:j]
    t = r[::-1]
    u = s[1::2]
    ls = list(s)
    print(s, len(s), ls, t, u)
    for x in r[j:i:-1]:
        print(x)
    return len(t)


def main() -> None:
    a = int(sys.argv[1])
    b = int(sys.argv[2])
    i = int(sys.argv[3])
    j = int(sys.argv[4])
    m = make(a, b)
    w = m[i:j]
    print(m, w, len(w))
    print(show(m, i, j), show(range(b, a, 5), j, i))


if __name__ == "__main__":
    main()
"""


def test_a_slice_of_a_range_with_a_run_time_step(tmp_path: Path):
    """A slice of a range parameter or of a range a function returns, whose step is known only at run time: the same
    clamped bounds (they depend on the slice's step only), its step the range's times the slice's. Agent proposal, not
    owner-confirmed."""
    _compare(tmp_path, VAR_STEP_SLICES, [["0", "20", "1", "4"], ["20", "0", "-2", "100"], ["5", "5", "0", "0"],
                                         ["-7", "30", "-100", "-1"]])


INLINE_COMPS = """
import sys


def tag(n: int) -> str:
    print("tag", n)
    return "#" + str(n)


def spread(xs: list[int]) -> int:
    return max(xs) - min(xs)


def main() -> None:
    xs = [int(t) for t in sys.argv[1].split(",")]
    print(sum(x for x in xs), len([x for x in xs if x > 1]))
    print(",".join(str(x) for x in xs))
    n = len([x for x in xs if x % 2 == 0]) + 1
    total = 0
    total += sum(x * x for x in xs)
    print(n, total, any(x > 3 for x in xs), sorted(xs, reverse=True), spread(xs))
    print(tag(sum(xs)), len(xs))


if __name__ == "__main__":
    main()
"""


def test_a_comprehension_or_reducer_inside_an_expression(tmp_path: Path):
    """A comprehension, a sum() / any() / all() / min() / max() / sorted(), or str.join() of a generator, inside an
    expression of a simple statement: built first into a hidden name, unless something with an effect is evaluated
    before it or it is in a part CPython may skip. Agent proposal, not owner-confirmed."""
    _compare(tmp_path, INLINE_COMPS, [["1"], ["3,1,2,4"], ["5,4,9,2"]])


IF_TESTS = """
import sys


def main() -> None:
    xs = [int(t) for t in sys.argv[1].split(",")]
    if any(x > 3 for x in xs):
        print("big")
    elif sum(x for x in xs) > 5:
        print("many")
    elif max(xs) == 2 and len(xs) > 1:
        print("two")
    else:
        print("small")
    for k in range(3):
        if len([x for x in xs if x > k]) >= 2:
            print(k, "at least two")
        if all(x != k for x in xs) or k == 0:
            print(k, "none or zero")


if __name__ == "__main__":
    main()
"""


def test_a_comprehension_or_reducer_in_an_if_test(tmp_path: Path):
    """The test of an `if` or `elif` may hold a comprehension or a reducer call: built just before the `if` in its own
    block (an `elif` only once the tests before it were false), each typed by the span Pyrefly gives it (an `if` line
    is not probed). Agent proposal, not owner-confirmed."""
    _compare(tmp_path, IF_TESTS, [["1"], ["3,1,2,4"], ["2,2"], ["1,2"], ["0,1"]])


FLOAT_STRS = """
import sys


def main() -> None:
    for t in sys.argv[1].split("|"):
        x = float(t)
        print(x, repr(x), x * 2)
    print(float(True), float(" 3 ") + 1)


if __name__ == "__main__":
    main()
"""


def test_float_of_a_str(tmp_path: Path):
    """`float(s)` of a str: CPython's float_from_string (surrounding whitespace, a sign, digits with single
    underscores between them, a fraction, an exponent, inf / infinity / nan in any case, Unicode decimal digits,
    an overflow to inf), correctly rounded; anything else is CPython's ValueError with the string's repr. Agent
    proposal, not owner-confirmed."""
    good = "1.5| -2e3 |1_000.25|inf|-Infinity|nAn|1e999|.5|5.|0.1|123456789012345678901234567890|4.9e-324|1e-400"
    _compare(tmp_path, FLOAT_STRS, [
        [good], ["\\u0661\\u0662.5".encode().decode("unicode_escape")], ["\\u20031.25\\u3000".encode().decode("unicode_escape")],
        ["1.5|abc"], ["1__0"], ["_1"], ["1_"], ["0x10"], [""], ["1e"], ["e5"], ["+"], ["1 2"], ["nan(1)"],
        ["inf_"], ["1.2.3"], ["- 1"], ["'q'"],
    ])


GRIDS = """
import sys


def grid(n: int, m: int) -> list[list[int]]:
    g: list[list[int]] = []
    for i in range(n):
        row = [i * m + j for j in range(m)]
        g.append(row)
    return g


def total(g: list[list[int]]) -> int:
    t = 0
    for row in g:
        for v in row:
            t += v
    return t


def main() -> None:
    n = int(sys.argv[1])
    m = int(sys.argv[2])
    g = grid(n, m)
    print(g, len(g), total(g))
    sq = [[x * x for x in row] for row in g]
    print(sq)
    if n > 0 and m > 0:
        g[0][0] = 10 ** 20
        r = g[n - 1]
        r.append(7)
        k = len(g[n - 1])
        print(g[0][0], g[n - 1], k, r[len(r) - 1])
    print(g, total(g))


if __name__ == "__main__":
    main()
"""


def test_a_list_of_lists_of_int(tmp_path: Path):
    """`list[list[int]]`: a list whose items are lists of int, shared as CPython shares them (`r = g[i]` is the row
    itself), built by append and by comprehensions, indexed twice, stored into, looped over and printed; any int
    fits in a row. Agent proposal, not owner-confirmed."""
    _compare(tmp_path, GRIDS, [["0", "0"], ["1", "1"], ["3", "4"], ["2", "0"]])


def test_a_library_takes_a_list_of_lists_and_waits_for_the_str_abi_for_str_rows(tmp_path: Path):
    """ABI version 4 (test_aot_lib_nested.py): a library's program check accepts list[list[int]]; at the boundary a
    list[list[str]] crosses it since the str ABI (version 5). Agent proposal, not owner-confirmed."""
    from typedpython.aot import program
    src = tmp_path / "m.py"
    src.write_text("def f(m: list[list[int]]) -> int:\n    return len(m)\n")
    assert program.analyze(src, library=True).findings == []


GRIDS2 = """
import sys


def main() -> None:
    n = int(sys.argv[1])
    m: list[list[int]] = [[1, 2], [3], []]
    a = [n, n + 1]
    m.append(a)
    m[1] = [7, 8, 9]
    print(m, len(m))
    last = m.pop()
    last.append(5)
    print(last, m)
    m.insert(0, [0])
    first = m.pop(0)
    print(first, m)
    c = m[:]
    c[0].append(100)
    c.append([42])
    print(m, c, len(c))
    s = m[1:]
    t = m[::-1]
    m.extend(s)
    print(s, t, m)
    if n > 0:
        q = m[n]
        print(q)


if __name__ == "__main__":
    main()
"""


def test_list_of_lists_display_store_pop_insert_copy_slice_extend(tmp_path: Path):
    """list[list[int]], stage 2: a display of rows, `m[i] = row`, pop() and pop(i), insert, a copy and a slice (new
    lists sharing the rows, as CPython's shallow copies do), extend; an index outside is CPython's IndexError.
    Agent proposal, not owner-confirmed."""
    _compare(tmp_path, GRIDS2, [["0"], ["1"], ["3"], ["9"]])


GRIDS3 = """
import sys


def main() -> None:
    n = int(sys.argv[1])
    m: list[list[int]] = [[1, 2], [3], [n], [1, 2]]
    o: list[list[int]] = [[1, 2], [3], [n], [1, 2]]
    p: list[list[int]] = [[1, 2], [4]]
    probe = [n]
    print([3] in m, probe in m, [9] not in m, m.count([1, 2]), m.index([3]))
    print(m == o, m != o, m < p, p > m, m <= o, m == p)
    m.remove([1, 2])
    print(m, m.index([1, 2]))
    big = [10 ** 30]
    m.append(big)
    print([10 ** 30] in m, m.index(probe))
    m.remove([7])


if __name__ == "__main__":
    main()
"""


def test_list_of_lists_search_compare_remove(tmp_path: Path):
    """list[list[int]], stage 3: `in`, count(), index(), remove() and the comparisons compare rows by value, as
    CPython's list does (the first unequal row decides; ValueError when no row is equal). Agent proposal, not
    owner-confirmed."""
    _compare(tmp_path, GRIDS3, [["0"], ["3"], ["5"]])


GRIDS_FS = """
import sys


def scale(g: list[list[float]], k: float) -> list[list[float]]:
    out: list[list[float]] = []
    for row in g:
        out.append([x * k for x in row])
    return out


def words(n: int) -> list[list[str]]:
    w: list[list[str]] = [["a", "b"], []]
    for i in range(n):
        w[1].append(str(i))
        w.append(["w" + str(i)])
    return w


def main() -> None:
    n = int(sys.argv[1])
    g: list[list[float]] = [[0.5, 1.0], [2.5]]
    g.append([n * 0.25])
    h = scale(g, 2.0)
    h[0][1] = -0.0
    r = h[1]
    r.append(1e300 * 10)
    print(g, h, len(h), h[0][0] + h[1][0], r)
    w = words(n)
    w[0][1] = "B"
    last = w.pop()
    c = w[:]
    c[0].append("z")
    print(w, last, c, len(w[1]), w[0][0] + w[1][0] if n > 0 else "-")
    wb: list[list[str]] = [["b"]]
    print(["a", "B", "z"] in w, w.index([]) if n == 0 else w.count(["a", "B", "z"]), w == c, w < wb)
    for ws in w:
        print(len(ws), ws)


if __name__ == "__main__":
    main()
"""


def test_lists_of_lists_of_float_and_of_str(tmp_path: Path):
    """list[list[float]] and list[list[str]]: the list[list[int]] stages with float rows and str rows (shared, built,
    indexed twice, stored into, popped, copied, looped over, printed); str rows are searched and compared by value,
    float rows are not compared (CPython tests each pair of floats by identity first, which an AOT program does not
    have). Agent proposal, not owner-confirmed."""
    _compare(tmp_path, GRIDS_FS, [["0"], ["1"], ["3"]])


GRIDS_SO = """
import sys


def holes(n: int) -> list[list[str | None]]:
    out: list[list[str | None]] = []
    for i in range(n):
        row: list[str | None] = []
        for j in range(i + 1):
            row.append(None if j % 2 == 1 else "r" + str(j))
        out.append(row)
    return out


def main() -> None:
    n = int(sys.argv[1])
    w = holes(n)
    w.append([None, "z"])
    last = w.pop()
    c = w[:]
    c.append(["q"])
    k = 0
    for r in w:
        for s in r:
            if s is not None:
                k += len(s)
    print(w, last, c, len(w), k)
    if n > 2:
        print(w[1][1], w[1][0], w[1], str(w[2]))


if __name__ == "__main__":
    main()
"""


def test_a_list_of_lists_of_str_or_none(tmp_path: Path):
    """list[list[str | None]] (#443, ABI 6): built, popped, copied, looped over, indexed twice, compared, printed with
    its None items, as CPython does. Agent proposal, not owner-confirmed."""
    _compare(tmp_path, GRIDS_SO, [["0"], ["1"], ["3"]])


def test_rows_of_str_or_none_are_not_compared_or_searched(tmp_path: Path):
    """A row of `str | None` items is not compared or searched (as a list[str | None] is not): refused, never a crash on
    a None item."""
    from typedpython.aot import program
    for line in ('    print(m[0] == ["a"])', '    print(["a"] in m)'):
        src = tmp_path / "m.py"
        src.write_text("def main() -> None:\n    m: list[list[str | None]] = [[\"a\", None]]\n" + line + "\n")
        with pytest.raises(aot.AotError):
            aot.generate_library(src, exports=["main"], prefix="r")


TUPLE_LIST_SORT = """
import sys


def main() -> None:
    ns = [int(t) for t in sys.argv[1].split(",")]
    ws = sys.argv[2].split(",")
    ps: list[tuple[int, str]] = []
    for i in range(len(ns)):
        ps.append((ns[i], ws[i % len(ws)]))
    qs = ps[:]
    ps.sort()
    print(ps)
    qs.sort(reverse=len(ns) > 2)
    print(qs)
    rs: list[tuple[str, int]] = []
    for w in ws:
        rs.append((w, len(w)))
    rs.sort(reverse=True)
    print(rs)


if __name__ == "__main__":
    main()
"""


def test_a_list_of_tuples_sorts_without_a_key(tmp_path: Path):
    """`ps.sort()` / `ps.sort(reverse=r)` of a list of tuples of int and str (design 4.3.2, S2c) orders as CPython
    compares tuples, element by element, equal items keeping their order. Agent proposal, not owner-confirmed."""
    _compare(tmp_path, TUPLE_LIST_SORT, [["1", "a"], ["3,1,3,2,1,3", "b,a,ccc,a"], ["5,5,5,2,8", "x,y"]])


def test_a_list_of_tuples_with_a_float_element_is_not_sorted(tmp_path: Path):
    src = ("def f(i: int) -> int:\n    ps = [(i * 0.5, 'a')]\n    ps.sort()\n    return 0\n\n\n"
           "def main() -> None:\n    print(f(1))\n\n\nif __name__ == \"__main__\":\n    main()\n")
    with pytest.raises(aot.AotError) as raised:
        aot.generate(_write(tmp_path, src))
    assert "float element" in str(raised.value)


POP_ROWS_LOOP = """
import sys


def main() -> None:
    n = int(sys.argv[1])
    m: list[list[int]] = [[i, i + 1] for i in range(n)]
    f: list[list[float]] = [[i * 0.5] for i in range(n)]
    s: list[list[str]] = [[str(i), "x"] for i in range(n)]
    total = 0
    while len(m) > 0:
        r = m.pop()
        r.append(1)
        total += sum(r)
    acc = 0.0
    while len(f) > 0:
        g = f.pop(0)
        acc += g[0]
    words = 0
    while len(s) > 0:
        w = s.pop()
        words += len(w[0]) + len(w)
    print(total, acc, words)


if __name__ == "__main__":
    main()
"""


def test_popping_bound_rows_in_a_loop_releases_each_row_once(tmp_path: Path, monkeypatch):
    """`r = m.pop()` of a list of lists in a loop: the row moves to `r`, so the pop's out slot must start empty on every
    pass (it held the previous row, which `r` already released: a double free that AddressSanitizer reports). No thread."""
    monkeypatch.setenv("TP_SANITIZE", "1")
    _compare(tmp_path, POP_ROWS_LOOP, [["0"], ["1"], ["5"], ["40"]])


BYTES_LIST_FIELD = """
class Box:
    bs: list[bytes]

    def __init__(self, first: bytes) -> None:
        self.bs = [first]


def main() -> None:
    x = Box(b"z")
    x.bs.append(b"ab")
    x.bs.append(b"\\x00\\xff")
    print(x.bs, len(x.bs), x.bs[1], x.bs[0] < x.bs[1])
    bs: list[bytes] = x.bs
    print(b"ab" in bs, bs.index(b"z"), bs.count(b"q"))
    for b in x.bs:
        print(b, len(b))
    bs.sort()
    print(x.bs)
    bs[0] = b"new"
    w: bytes = x.bs.pop()
    print(w, x.bs, f"{x.bs}", str(x.bs))
    x.bs = []
    x.bs.append(b"")
    x.bs.insert(0, b"k")
    print(x.bs)
    x.bs = [b"1", b"2"]
    print(x.bs)


if __name__ == "__main__":
    main()
"""


def test_list_of_bytes_field_and_item_store(tmp_path: Path):
    """#443 T1d: a class field `list[bytes]` (a `tpa_str_list` of kind-1 items, as the local), and `xs[i] = b` of a
    list[bytes]. Red before: the field was left to the interpreter and the store was "stores bytes into a list of str"."""
    _compare(tmp_path, BYTES_LIST_FIELD, [[]])
