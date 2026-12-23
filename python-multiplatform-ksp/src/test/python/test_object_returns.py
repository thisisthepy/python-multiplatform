"""Extension mode: a function declared to return an int, a float or a bool that has an object returns that object, as
CPython does (`frontend._as_object`); tuple displays; the object a comparison gives. Every row compares the compiled
function with the interpreted one: result and its type, exception, and the calls of user code in their order."""
from __future__ import annotations

import collections
import re
import sys
from unittest import mock

import pytest

from conftest import decorate_compiled
from test_str_dict import build_source

SOURCE = '''
from collections.abc import Sized


def pair(v: object) -> bool:
    return isinstance(v, (list, tuple))


def tests(v: object, w: object) -> int:
    n: int = 0
    if isinstance(v, (list, tuple)):
        n += 1
    if isinstance(w, list):
        n += 2
    return n


def same(v: Sized, n: int) -> bool:
    return len(v) == n


def size(v: Sized) -> int:
    return len(v)


def size_or(v: object) -> int:
    if isinstance(v, (list, tuple)):
        return len(v)
    return -1


def get(d: dict[str, int], k: str) -> int:
    return d[k]


def plus(d: dict[str, int], k: str) -> int:
    x: int = d[k]
    return x + 1


def getf(d: dict[str, float], k: str) -> float:
    return d[k]


def total(d: dict[str, int], ks: list[str]) -> int:
    t = 0
    for k in ks:
        t += d[k]
    return t


def both(d: dict[str, int], k: str) -> bool:
    return len(d) == 2 and k in d


def either(a: object, b: object, c: object) -> bool:
    return a == b or b == c or a is c


def mixed(n: int, a: object, b: object) -> bool:
    return n > 3 and a == b


def equal(a: object, b: object) -> bool:
    return a == b


def made(a: object, n: int) -> object:
    return [].__class__((a, (n, a), n + 1))


def doubled(d: dict[str, int], k: str) -> int:
    return get(d, k) + get(d, k)


def down(d: dict[str, int], n: int) -> int:
    if n == 0:
        return d["x"]
    return down(d, n - 1)


def native(n: int) -> int:
    return n * 2
'''
# (only a function with a loop is compiled this way: a loop of no turns is put in front of each)
SOURCE = re.sub(r"(?m)^(def (?!native).*:)$", r"\1\n    for _ in range(0):\n        pass", SOURCE)
NAMES = ["pair", "tests", "same", "size", "size_or", "get", "plus", "getf", "total", "both", "either", "mixed", "equal",
         "made", "doubled", "down", "native"]


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    proved, diags, module = build_source(tmp_path_factory.mktemp("objret"), decorate_compiled(SOURCE), "objret")
    assert not diags
    return proved, module


LOG: list[str] = []


class Len:
    def __init__(self, n):
        self.n = n

    def __len__(self):
        LOG.append("len")
        if self.n < 0:
            raise RuntimeError("no length")
        return self.n


class Count(list):
    def __len__(self):
        LOG.append("sub len")
        return 7


class Claims:
    @property
    def __class__(self):
        LOG.append("__class__")
        return tuple


class Odd:                          # its comparison gives an object with a truth value of its own
    def __init__(self, name, truth):
        self.name, self.truth = name, truth

    def __eq__(self, other):
        LOG.append(f"{self.name} ==")
        return Odd(self.name + "'", self.truth)

    __hash__ = None

    def __bool__(self):
        LOG.append(f"{self.name} bool")
        if self.truth is None:
            raise ValueError("no truth")
        return self.truth

    def __repr__(self):
        return f"Odd({self.name})"


class Key(str):
    def __hash__(self):
        LOG.append("hash")
        return str.__hash__(self)

    def __eq__(self, other):
        LOG.append("eq")
        return str.__eq__(self, other)


Point = collections.namedtuple("Point", "x y")
VALUES = [lambda: [1, 2], lambda: (1,), lambda: "ab", lambda: Point(1, 2), lambda: Count(), Claims, mock.Mock,
          lambda: 3, lambda: None, lambda: {"a": 1}, lambda: Len(2), lambda: Len(-1), lambda: range(2)]
HOLDS = [1, True, 2**70, 1.5, "s", None, -0.0]


def outcome(fn, args):
    LOG.clear()
    try:
        r = fn(*args)
        got = (type(r), repr(r))
    except Exception as e:
        got = (type(e), str(e))
    return got, list(LOG)


def rows():
    for i, make in enumerate(VALUES):
        yield f"v{i}", "pair", lambda make=make: (make(),)
        yield f"v{i}", "tests", lambda make=make: (make(), make())
        yield f"v{i}", "size", lambda make=make: (make(),)
        yield f"v{i}", "size_or", lambda make=make: (make(),)
        yield f"v{i}", "same", lambda make=make: (make(), 2)
    for i, x in enumerate(HOLDS):
        for name in ("get", "plus", "getf", "doubled", "both"):
            yield f"h{i}", name, lambda x=x: ({"a": x, "b": 2}, "a")
        yield f"h{i}", "total", lambda x=x: ({"a": x, "b": 2}, ["b", "a", "b"])
        yield f"h{i}", "down", lambda x=x: ({"x": x}, 4)
        yield f"h{i}", "made", lambda x=x: (x, 2**62)
    for name in ("get", "plus", "total", "both"):
        yield "missing", name, lambda name=name: ({"a": 1}, ["z"] if name == "total" else "z")
        yield "key", name, lambda name=name: ({"a": 1, "b": 2}, [Key("a")] if name == "total" else Key("a"))
        yield "default", name, lambda name=name: (collections.defaultdict(int), ["z"] if name == "total" else "z")
        yield "wrong", name, lambda: (None, "z")
    for truth in (True, False, None):
        for name in ("either", "equal", "mixed"):
            for n in (5, 1):
                def make(name=name, truth=truth, n=n):
                    a, b, c = (Odd(x, truth) for x in "abc")
                    return {"either": (a, b, c), "equal": (a, b), "mixed": (n, a, b)}[name]
                yield f"odd {truth} {n}", name, make
    nan = float("nan")
    yield "nan", "equal", lambda: (nan, nan)
    yield "nan", "either", lambda: (nan, nan, nan)
    yield "big", "native", lambda: (2**62,)


ROWS = list(rows())


@pytest.mark.parametrize("label, name, make", ROWS, ids=[f"{n}-{label}" for label, n, _ in ROWS])
def test_same_as_interpreted(built, label, name, make):
    _, module = built
    assert outcome(getattr(module, name), make()) == outcome(module.__typedpython_interpreted__[name], make())


def test_the_compiled_set(built):
    proved, module = built
    assert [f.name for f in proved.functions] == NAMES and not proved.skipped
    by_name = {f.name: f for f in proved.functions}
    assert by_name["native"].returns.name == "I64"              # what compiled before keeps its native result
    assert {by_name[n].returns.name for n in NAMES if n != "native"} == {"OBJ"}


def test_the_object_itself_is_returned(built):
    _, module = built
    x = 2**70
    assert module.get({"a": x}, "a") is x
    odd = Odd("a", False)
    assert module.mixed(1, odd, odd) is False


def test_a_rebound_builtin_is_the_one_called(built):
    _, module = built
    for name, value in (("len", lambda v: "mine"), ("isinstance", lambda v, c: (v, c))):
        setattr(module, name, value)
        try:
            for fn in ("pair", "size", "same", "size_or"):
                args = ([1],) if fn != "same" else ([1], 1)
                assert outcome(getattr(module, fn), args) == outcome(module.__typedpython_interpreted__[fn], args)
        finally:
            delattr(module, name)


def test_no_reference_is_lost_or_kept(built):
    _, module = built
    d, held, key = {"a": object()}, object(), "a"
    probes = [d, d["a"], held]
    before = [sys.getrefcount(p) for p in probes]
    for _ in range(200):
        module.get(d, key)
        module.pair(held)
        module.equal(held, d)
        module.either(held, d, held)
        module.made(held, 1)
        with pytest.raises(TypeError):
            module.size(held)
        with pytest.raises(KeyError):
            module.both(d, key) or module.get(d, "zz")
    assert [sys.getrefcount(p) for p in probes] == before


def test_a_small_function_without_a_loop_stays_interpreted(tmp_path):
    """It is faster there (#705): a compiled one is behind a C call and does the same object operations."""
    proved, _, _ = build_source(tmp_path, decorate_compiled("""
def pair(v: object) -> bool:
    return isinstance(v, (list, tuple))


def get(d: dict[str, int], k: str) -> int:
    return d[k]


def total(d: dict[str, int], ks: list[str]) -> int:
    t = 0
    for k in ks:
        t += d[k]
    return t
"""), "smallfn")
    assert [f.name for f in proved.functions] == ["total"] and set(proved.skipped) == {"pair", "get"}


def test_a_constant_tuple_stays_interpreted(tmp_path):
    """CPython makes `(1, 2)` once, so `f() is f()`: a new tuple at each call would show."""
    proved, _, module = build_source(tmp_path, decorate_compiled("def f() -> object:\n    for _ in range(0):\n        pass\n    x = (1, (-2, 3))\n    return x\n"),
                                     "consttuple")
    assert "f" in proved.skipped and module.f() is module.f()
