"""AOT library output: tuples across the library boundary (ABI version 7, #443 S2 item 5).

A tuple parameter `p: tuple[A, B]` (elements int, float, bool or str) is one C parameter per element, each in the
vocabulary of its type (a str element is `const char *, int64_t` as a str parameter is), named `p__0`, `p__1`; its
entries in the description carry "tuple": "p" and "index": i. A `list[tuple[A, B]]` parameter or result (elements int,
float or str) is one list handle per element position, all of one length (the program holds such a list that way,
typedpython/tuples.py); a parameter's entries carry "tuple" and "index" too, and a function returning one has
"returns_tuple_list": true. A nested tuple, or an element kind whose list does not cross the boundary, is refused.

The shape is the leader's decision (A)+(B) of 2026-12-03, not owner-confirmed; the names and the messages are agent
proposals, not owner-confirmed.
"""
import ctypes
import importlib.util
import json
from types import SimpleNamespace

import pytest

from typedpython import aot
from typedpython.aot import cc, library
from test_aot_lib_dict import need_cc, write

PREFIX = "tl"

TLIB = '''
def tsum(p: tuple[int, str]) -> int:
    return p[0] + len(p[1])


def tmix(a: int, p: tuple[float, bool, str], b: int) -> str:
    if p[1]:
        return p[2] * (a + b) + str(p[0])
    return p[2]


def total(xs: list[tuple[int, str]]) -> int:
    n = 0
    for k, s in xs:
        n += k * len(s)
    return n


def fsum(xs: list[tuple[float, int]]) -> float:
    t = 0.0
    for x, k in xs:
        t += x * k
    return t


def make_pairs(n: int) -> list[tuple[int, str]]:
    one: list[tuple[int, str]] = [(0, "")]
    out = one * n
    for i in range(n):
        out[i] = (i * i, "x" * i)
    return out


def scaled(xs: list[tuple[float, int]], f: float) -> list[tuple[float, int]]:
    one: list[tuple[float, int]] = [(0.0, 0)]
    out = one * len(xs)
    i = 0
    for x, k in xs:
        out[i] = (x * f, k + 1)
        i += 1
    return out


def dot(ps: list[tuple[float, float]]) -> float:
    t = 0.0
    for a, b in ps:
        t += a * b
    return t


if __name__ == "__main__":
    print(tsum((1, "a")))
'''
EXPORTS = ["tsum", "tmix", "total", "fsum", "make_pairs", "scaled", "dot"]
VP = ctypes.c_void_p
CT = {"i64": ctypes.c_int64, "f64": ctypes.c_double, "bool": ctypes.c_uint8}


class TLib:
    def __init__(self, path, desc):
        self.desc = desc
        self.cdll = ctypes.CDLL(str(path))
        self.fn = {}
        for f in desc["functions"]:
            c = getattr(self.cdll, f["symbol"])
            c.restype = ctypes.c_int
            args = []
            for p in f["params"]:
                args += [ctypes.c_char_p, ctypes.c_int64] if p["type"] == "str" else [CT.get(p["type"], VP)]
            for t in f["returns"]:
                args += ([ctypes.POINTER(VP), ctypes.POINTER(ctypes.c_int64)] if t == "str"
                         else [ctypes.POINTER(CT.get(t, VP))])
            c.argtypes = args
            self.fn[f["name"]] = (c, f)
        self.free = getattr(self.cdll, desc["runtime"]["free"])
        self.free.restype, self.free.argtypes = None, [VP]
        self.last = getattr(self.cdll, desc["runtime"]["last_error"])
        self.last.restype = ctypes.c_int
        self.last.argtypes = [ctypes.POINTER(ctypes.c_char_p), ctypes.POINTER(ctypes.c_char_p)]

    def ops(self, kind):
        e = self.desc["lists"][kind]
        ns = SimpleNamespace(**{k: getattr(self.cdll, v) for k, v in e.items() if k != "element"})
        ns.new.restype, ns.new.argtypes = VP, [ctypes.c_int64]
        ns.len.restype, ns.len.argtypes = ctypes.c_int64, [VP]
        ns.release.restype, ns.release.argtypes = None, [VP]
        if hasattr(ns, "data"):
            ns.data.restype, ns.data.argtypes = VP, [VP]
        if kind == "str_list":
            ns.get.argtypes = [VP, ctypes.c_int64, ctypes.POINTER(VP), ctypes.POINTER(ctypes.c_int64)]
            ns.set.argtypes = [VP, ctypes.c_int64, ctypes.c_char_p, ctypes.c_int64]
        elif kind == "int_list":
            ns.get.argtypes = [VP, ctypes.c_int64, ctypes.POINTER(ctypes.c_int64)]
            ns.set.argtypes = [VP, ctypes.c_int64, ctypes.c_int64]
        return ns

    def new(self, kind, items):
        o = self.ops(kind)
        h = o.new(len(items))
        assert h
        if kind in ("i64_list", "f64_list"):
            arr = ctypes.cast(o.data(h), ctypes.POINTER(ctypes.c_int64 if kind == "i64_list" else ctypes.c_double))
            for i, v in enumerate(items):
                arr[i] = v
        else:
            for i, v in enumerate(items):
                if kind == "str_list":
                    b = v.encode()
                    assert o.set(h, i, b, len(b)) == 0
                else:
                    assert o.set(h, i, v) == 0
        return h

    def items(self, kind, h):
        o = self.ops(kind)
        n = o.len(h)
        if kind in ("i64_list", "f64_list"):
            arr = ctypes.cast(o.data(h), ctypes.POINTER(ctypes.c_int64 if kind == "i64_list" else ctypes.c_double))
            return [arr[i] for i in range(n)]
        out = []
        for i in range(n):
            if kind == "str_list":
                p, ln = VP(), ctypes.c_int64()
                assert o.get(h, i, ctypes.byref(p), ctypes.byref(ln)) == 0
                out.append(ctypes.string_at(p.value, ln.value).decode())
                self.free(p)
            else:
                v = ctypes.c_int64()
                assert o.get(h, i, ctypes.byref(v)) == 0
                out.append(v.value)
        return out

    def release(self, kind, h):
        self.ops(kind).release(h)

    def call(self, name, *cargs):
        c, f = self.fn[name]
        outs, refs = [], []
        for t in f["returns"]:
            if t == "str":
                pair = (VP(), ctypes.c_int64(-1))
                outs.append(pair)
                refs += [ctypes.byref(pair[0]), ctypes.byref(pair[1])]
            else:
                o = CT.get(t, VP)()
                outs.append(o)
                refs.append(ctypes.byref(o))
        status = c(*cargs, *refs)
        values = []
        for t, o in zip(f["returns"], outs):
            if t == "str":
                if status == 0:
                    values.append(ctypes.string_at(o[0].value, o[1].value).decode())
                    self.free(o[0])
                else:
                    values.append(None)
            else:
                values.append(o.value)
        return status, values

    def error(self):
        cn, msg = ctypes.c_char_p(), ctypes.c_char_p()
        if self.last(ctypes.byref(cn), ctypes.byref(msg)) != 0:
            return None
        return cn.value.decode(), msg.value.decode()


def reference(path):
    spec = importlib.util.spec_from_file_location("tlib_ref", str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def tlib(tmp_path_factory):
    need_cc()
    tmp = tmp_path_factory.mktemp("tlib")
    src = write(tmp, TLIB, "tlib")
    c_text, header, description = aot.generate_library(src, exports=EXPORTS, prefix=PREFIX)
    path = cc.compile_library(c_text, tmp / "out", library.library_file_name(PREFIX))
    return SimpleNamespace(lib=TLib(path, json.loads(json.dumps(description))), ref=reference(src), c=c_text,
                           header=header, description=description)


def fns(d):
    return {f["name"]: f for f in d["functions"]}


def test_the_description_has_one_entry_per_element_with_tuple_and_index(tlib):
    d = tlib.description
    assert d["abi_version"] == 7 == library.ABI_VERSION
    f = fns(d)
    assert f["tsum"]["params"] == [{"name": "p__0", "type": "i64", "tuple": "p", "index": 0},
                                   {"name": "p__1", "type": "str", "tuple": "p", "index": 1}]
    assert f["tmix"]["params"] == [{"name": "a", "type": "i64"},
                                   {"name": "p__0", "type": "f64", "tuple": "p", "index": 0},
                                   {"name": "p__1", "type": "bool", "tuple": "p", "index": 1},
                                   {"name": "p__2", "type": "str", "tuple": "p", "index": 2},
                                   {"name": "b", "type": "i64"}]
    total = f["total"]["params"]
    assert [(p["name"], p["tuple"], p["index"]) for p in total] == [("xs__0", "xs", 0), ("xs__1", "xs", 1)]
    assert total[0]["type"] in ("i64_list", "int_list") and total[1]["type"] == "str_list"
    assert [p["type"] for p in f["fsum"]["params"]] == ["f64_list", "i64_list"] or \
        [p["type"] for p in f["fsum"]["params"]] == ["f64_list", "int_list"]
    assert f["make_pairs"]["returns_tuple_list"] is True
    assert f["make_pairs"]["returns"][0] in ("i64_list", "int_list") and f["make_pairs"]["returns"][1] == "str_list"
    assert f["scaled"]["returns_tuple_list"] is True and f["scaled"]["returns"][0] == "f64_list"
    assert "returns_tuple_list" not in f["tsum"]
    h = tlib.header
    assert "TL_API int tl_tsum(int64_t p_p__0, const char *p_p__1, int64_t p_p__1_len, int64_t *out);" in h


def test_a_tuple_parameter_is_called_element_by_element(tlib):
    lib, ref = tlib.lib, tlib.ref
    for p in [(3, "abc"), (-7, ""), (2**40, "héllo")]:
        b = p[1].encode()
        assert lib.call("tsum", p[0], b, len(b)) == (0, [ref.tsum(p)])
    for a, p, b in [(1, (2.5, True, "ab"), 2), (0, (0.0, False, "z"), 0), (2, (-1.5, True, "q"), -1)]:
        s = p[2].encode()
        assert lib.call("tmix", a, p[0], p[1], s, len(s), b) == (0, [ref.tmix(a, p, b)])


def test_a_list_of_tuples_parameter_is_one_list_per_element(tlib):
    lib, ref = tlib.lib, tlib.ref
    ps = fns(tlib.description)["total"]["params"]
    xs = [(1, "a"), (5, "bcd"), (-2, "ef")]
    h0 = lib.new(ps[0]["type"], [x[0] for x in xs])
    h1 = lib.new("str_list", [x[1] for x in xs])
    assert lib.call("total", h0, h1) == (0, [ref.total(xs)])
    lib.release(ps[0]["type"], h0)
    lib.release("str_list", h1)
    fp = fns(tlib.description)["fsum"]["params"]
    ys = [(0.5, 2), (1.25, -4)]
    g0, g1 = lib.new("f64_list", [y[0] for y in ys]), lib.new(fp[1]["type"], [y[1] for y in ys])
    assert lib.call("fsum", g0, g1) == (0, [ref.fsum(ys)])
    lib.release("f64_list", g0)
    lib.release(fp[1]["type"], g1)


def test_element_lists_of_different_lengths_or_one_list_twice_are_a_type_error(tlib):
    lib = tlib.lib
    fp = fns(tlib.description)["fsum"]["params"]
    g0, g1 = lib.new("f64_list", [1.0, 2.0]), lib.new(fp[1]["type"], [1])
    assert lib.call("fsum", g0, g1)[0] == -1
    assert lib.error() == ("TypeError", "the element lists of argument 'xs' differ in length")
    lib.release("f64_list", g0)
    lib.release(fp[1]["type"], g1)
    h = lib.new("f64_list", [1.0, 2.0])
    assert lib.call("dot", h, h)[0] == -1
    assert lib.error() == ("TypeError", "the element lists of argument 'ps' are one list")
    h2 = lib.new("f64_list", [3.0, 4.0])
    assert lib.call("dot", h, h2) == (0, [tlib.ref.dot([(1.0, 3.0), (2.0, 4.0)])])
    lib.release("f64_list", h)
    lib.release("f64_list", h2)


def test_a_list_of_tuples_result_is_one_list_per_element(tlib):
    lib, ref = tlib.lib, tlib.ref
    f = fns(tlib.description)["make_pairs"]
    for n in (0, 1, 4):
        status, (r0, r1) = lib.call("make_pairs", n)
        assert status == 0
        got = list(zip(lib.items(f["returns"][0], r0), lib.items("str_list", r1)))
        assert got == ref.make_pairs(n)
        lib.release(f["returns"][0], r0)
        lib.release("str_list", r1)
    sp = fns(tlib.description)["scaled"]
    xs = [(1.5, 1), (-2.0, 7)]
    h0, h1 = lib.new("f64_list", [x[0] for x in xs]), lib.new(sp["params"][1]["type"], [x[1] for x in xs])
    status, (r0, r1) = lib.call("scaled", h0, h1, 2.0)
    assert status == 0
    assert list(zip(lib.items("f64_list", r0), lib.items(sp["returns"][1], r1))) == ref.scaled(xs, 2.0)
    for k, h in [("f64_list", h0), (sp["params"][1]["type"], h1), ("f64_list", r0), (sp["returns"][1], r1)]:
        lib.release(k, h)


# --- refusals --------------------------------------------------------------------------------------

REJECT = '''
def nested(p: tuple[int, tuple[int, int]]) -> int:
    return p[0]


def bools(xs: list[tuple[int, bool]]) -> int:
    return len(xs)


def gives_bools(n: int) -> list[tuple[int, bool]]:
    return [(n, True)]


def nested_list(xs: list[tuple[int, tuple[int, int]]]) -> int:
    return len(xs)


def list_elem(p: tuple[int, list[int]]) -> int:
    return p[0]


def ok(p: tuple[int, int]) -> int:
    return p[0] + p[1]
'''


@pytest.mark.parametrize("name, words", [
    ("nested", "nested tuple"),
    ("bools", "list[bool]"),
    ("gives_bools", "list[bool]"),
    ("nested_list", "nested tuple"),
    ("list_elem", "tuple element"),
])
def test_tuples_the_boundary_cannot_carry_are_refused_with_a_reason(tmp_path, name, words):
    path = write(tmp_path, REJECT, "rej")
    with pytest.raises(aot.AotError) as raised:
        aot.generate_library(path, exports=[name], prefix="p")
    assert {(f.rule, f.name) for f in raised.value.findings} == {("aot/export", name)}
    assert words in str(raised.value)


def test_a_tuple_of_ints_parameter_is_exported(tmp_path):
    path = write(tmp_path, REJECT, "rej")
    _, h, d = aot.generate_library(path, exports=["ok"], prefix="p")
    assert [p["name"] for p in d["functions"][0]["params"]] == ["p__0", "p__1"]
    assert "P_API int p_ok(int64_t p_p__0, int64_t p_p__1, int64_t *out);" in h
