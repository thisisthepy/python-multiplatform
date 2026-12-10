"""AOT library output: a list of lists across the library boundary (ABI version 4, #443).

`list[list[int]]` and `list[list[float]]` parameters and results of exported functions, as the opaque counted handles
`<p>_int_list_list` (rows `<p>_int_list`) and `<p>_f64_list_list` (rows `<p>_f64_list`) with `_new`, `_append`, `_len`,
`_get` (a new reference to the row), `_set`, `_retain` and `_release`. The consumer is ctypes, as in test_aot_lib_dict.py:
every exported function is called through the C ABI and compared with the SAME source imported as a plain module. The
reference count of a handle is its first 8 bytes.

The rule that lets one handle be shared by threads without a lock: an exported function never writes a list-of-lists
parameter (aot/library-nested-write, checked through the callees it passes the list to); its rows are written by the rules
of their own kind. ONE library is built here (`nlib`); the refusals need no compiler.

The shape is the leader's decision of 2026-11-30 (not owner-confirmed); the names and messages are agent proposals, not
owner-confirmed.
"""
import ctypes
import importlib.util
import json
import struct
import threading
from types import SimpleNamespace

import pytest

from typedpython import aot
from typedpython.aot import cc, library
from test_aot_lib_dict import need_cc, write

PREFIX = "nl"

NLIB = '''
def total(m: list[list[int]]) -> int:
    s = 0
    for row in m:
        for v in row:
            s += v
    return s


def first(m: list[list[int]]) -> int:
    return m[0][0] + len(m)


def via_helper(m: list[list[int]]) -> int:
    return total(m) * 2


def grid(n: int) -> list[list[int]]:
    out: list[list[int]] = []
    for i in range(n):
        row = [0] * 3
        for j in range(3):
            row[j] = i * 10 + j
        out.append(row)
    return out


def bump(m: list[list[int]], v: int) -> None:
    r = m[0]
    r[0] = v


def same(m: list[list[float]]) -> list[list[float]]:
    return m


def fsum(m: list[list[float]]) -> float:
    s = 0.0
    for row in m:
        for v in row:
            s += v
    return s


def scaled(m: list[list[float]], f: float) -> list[list[float]]:
    out: list[list[float]] = []
    for row in m:
        out.append([v * f for v in row])
    return out


if __name__ == "__main__":
    print(total(grid(2)))
'''
EXPORTS = ["total", "first", "via_helper", "grid", "bump", "same", "fsum", "scaled"]
CT = {"i64": ctypes.c_int64, "f64": ctypes.c_double, "bool": ctypes.c_uint8}
ARG_CT = {**CT, "int_list_list": ctypes.c_void_p, "f64_list_list": ctypes.c_void_p}


class NLib:
    """The library through ctypes, every signature from its description."""

    def __init__(self, path, desc):
        self.desc = desc
        self.cdll = ctypes.CDLL(str(path))
        self.fn = {}
        for f in desc["functions"]:
            c = getattr(self.cdll, f["symbol"])
            c.restype = ctypes.c_int
            c.argtypes = [ARG_CT[p["type"]] for p in f["params"]] + [ctypes.POINTER(ARG_CT[t]) for t in f["returns"]]
            self.fn[f["name"]] = (c, f)
        vp = ctypes.c_void_p
        self.nested = {}
        for kind, syms in desc["nested_lists"].items():
            ns = SimpleNamespace(row=syms["row"], **{k: getattr(self.cdll, syms[k]) for k in
                                                     ("new", "append", "len", "get", "set", "retain", "release")})
            ns.new.restype, ns.new.argtypes = vp, []
            ns.append.restype, ns.append.argtypes = ctypes.c_int, [vp, vp]
            ns.len.restype, ns.len.argtypes = ctypes.c_int64, [vp]
            ns.get.restype, ns.get.argtypes = ctypes.c_int, [vp, ctypes.c_int64, ctypes.POINTER(vp)]
            ns.set.restype, ns.set.argtypes = ctypes.c_int, [vp, ctypes.c_int64, vp]
            ns.retain.restype, ns.retain.argtypes = None, [vp]
            ns.release.restype, ns.release.argtypes = None, [vp]
            self.nested[kind] = ns
        ls = desc["lists"]
        il = ls["int_list"]
        self.il = SimpleNamespace(**{k: getattr(self.cdll, il[k]) for k in ("new", "len", "get", "set", "release")})
        self.il.new.restype, self.il.new.argtypes = vp, [ctypes.c_int64]
        self.il.len.restype, self.il.len.argtypes = ctypes.c_int64, [vp]
        self.il.get.restype, self.il.get.argtypes = ctypes.c_int, [vp, ctypes.c_int64, ctypes.POINTER(ctypes.c_int64)]
        self.il.set.restype, self.il.set.argtypes = ctypes.c_int, [vp, ctypes.c_int64, ctypes.c_int64]
        self.il.release.restype, self.il.release.argtypes = None, [vp]
        fl = ls["f64_list"]
        self.fl = SimpleNamespace(**{k: getattr(self.cdll, fl[k]) for k in ("new", "len", "data", "release")})
        self.fl.new.restype, self.fl.new.argtypes = vp, [ctypes.c_int64]
        self.fl.len.restype, self.fl.len.argtypes = ctypes.c_int64, [vp]
        self.fl.data.restype, self.fl.data.argtypes = vp, [vp]
        self.fl.release.restype, self.fl.release.argtypes = None, [vp]
        self.last = getattr(self.cdll, desc["runtime"]["last_error"])
        self.last.restype = ctypes.c_int
        self.last.argtypes = [ctypes.POINTER(ctypes.c_char_p), ctypes.POINTER(ctypes.c_char_p)]

    def row(self, kind, values):
        if kind == "int_list_list":
            h = self.il.new(len(values))
            for i, x in enumerate(values):
                assert self.il.set(h, i, x) == 0
            return h
        h = self.fl.new(len(values))
        if values:
            arr = (ctypes.c_double * len(values)).from_address(self.fl.data(h))
            for i, x in enumerate(values):
                arr[i] = x
        return h

    def new(self, kind, rows):
        """A list of lists the caller builds: each row made, appended (the list retains it) and released."""
        ns = self.nested[kind]
        h = ns.new()
        assert h
        for r in rows:
            rh = self.row(kind, r)
            assert ns.append(h, rh) == 0
            (self.il if kind == "int_list_list" else self.fl).release(rh)
        return h

    def row_values(self, kind, rh):
        if kind == "int_list_list":
            out, v = [], ctypes.c_int64()
            for i in range(self.il.len(rh)):
                assert self.il.get(rh, i, ctypes.byref(v)) == 0
                out.append(v.value)
            return out
        n = self.fl.len(rh)
        return list((ctypes.c_double * n).from_address(self.fl.data(rh))) if n else []

    def values(self, kind, h):
        ns = self.nested[kind]
        out = []
        for i in range(ns.len(h)):
            rh = ctypes.c_void_p()
            assert ns.get(h, i, ctypes.byref(rh)) == 0, self.error()
            out.append(self.row_values(kind, rh.value))
            (self.il if kind == "int_list_list" else self.fl).release(rh.value)
        return out

    @staticmethod
    def rc(h):
        return ctypes.c_int64.from_address(h).value

    def call(self, name, *args):
        c, f = self.fn[name]
        outs = [ARG_CT[t]() for t in f["returns"]]
        status = c(*args, *[ctypes.byref(o) for o in outs])
        return status, [o.value for o in outs]

    def error(self):
        cn, msg = ctypes.c_char_p(), ctypes.c_char_p()
        if self.last(ctypes.byref(cn), ctypes.byref(msg)) != 0:
            return None
        return cn.value.decode("utf-8"), msg.value.decode("utf-8")


def reference(path):
    spec = importlib.util.spec_from_file_location("nlib_ref", str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def nlib(tmp_path_factory):
    need_cc()
    tmp = tmp_path_factory.mktemp("nlib")
    src = write(tmp, NLIB, "nlib")
    c_text, header, description = aot.generate_library(src, exports=EXPORTS, prefix=PREFIX)
    path = cc.compile_library(c_text, tmp / "out", library.library_file_name(PREFIX))
    return SimpleNamespace(lib=NLib(path, json.loads(json.dumps(description))), ref=reference(src), c=c_text,
                           header=header, description=description)


def test_the_description_and_the_header_name_the_nested_kinds_the_signatures_use(nlib):
    d, h = nlib.description, nlib.header
    assert d["abi_version"] == 7
    assert {"int_list_list", "f64_list_list"} <= set(library.VOCABULARY)
    types = {f["name"]: ([p["type"] for p in f["params"]], f["returns"]) for f in d["functions"]}
    assert types["total"] == (["int_list_list"], ["i64"]) and types["grid"] == (["i64"], ["int_list_list"])
    assert types["same"] == (["f64_list_list"], ["f64_list_list"])
    assert d["nested_lists"]["int_list_list"] == {
        "row": "int_list", "new": "nl_int_list_list_new", "append": "nl_int_list_list_append",
        "len": "nl_int_list_list_len", "get": "nl_int_list_list_get", "set": "nl_int_list_list_set",
        "retain": "nl_int_list_list_retain", "release": "nl_int_list_list_release"}
    assert d["nested_lists"]["f64_list_list"]["row"] == "f64_list"
    assert "int_list" in d["lists"]                 # the rows' kind comes with it
    assert "typedef struct nl_int_list_list nl_int_list_list;" in h
    assert "NL_API int nl_int_list_list_get(const nl_int_list_list *l, int64_t i, nl_int_list **row);" in h
    assert "NL_API int nl_f64_list_list_append(nl_f64_list_list *l, nl_f64_list *row);" in h
    assert "NL_API int nl_total(nl_int_list_list *p_m, int64_t *out);" in h
    assert " * Lists of lists (nl_int_list_list, nl_f64_list_list)" in h


def test_a_library_without_a_nested_list_has_no_nested_entry(tmp_path):
    src = write(tmp_path, '''
def f(x: int) -> int:
    return x + 1
''')
    _, h, d = aot.generate_library(src, exports=["f"], prefix="nn")
    assert d["abi_version"] == 7 and "nested_lists" not in d and "_list_list" not in h


@pytest.mark.parametrize("rows", [[], [[]], [[1, 2, 3], [4], []], [[-5, 2 ** 61], [7]]])
def test_a_caller_built_int_list_list_is_read_as_cpython_reads_it(nlib, rows):
    lib, ref = nlib.lib, nlib.ref
    h = lib.new("int_list_list", rows)
    assert lib.call("total", h) == (0, [ref.total(rows)])
    assert lib.call("via_helper", h) == (0, [ref.via_helper(rows)])
    assert lib.rc(h) == 1
    lib.nested["int_list_list"].release(h)


@pytest.mark.parametrize("n", [0, 1, 4])
def test_a_returned_list_of_lists_has_the_rows_cpython_gives(nlib, n):
    lib, ref = nlib.lib, nlib.ref
    status, (h,) = lib.call("grid", n)
    assert status == 0 and lib.rc(h) == 1 and lib.error() is None
    assert lib.values("int_list_list", h) == ref.grid(n)
    lib.nested["int_list_list"].release(h)


def test_float_rows_keep_their_bits_and_a_returned_argument_keeps_its_identity(nlib):
    lib, ref = nlib.lib, nlib.ref
    rows = [[0.1, -0.0, 1e308], [float("inf")], []]
    h = lib.new("f64_list_list", rows)
    status, (s,) = lib.call("fsum", h)
    assert status == 0 and struct.pack("<d", s) == struct.pack("<d", ref.fsum(rows))
    status, (o,) = lib.call("scaled", h, 2.5)
    got = lib.values("f64_list_list", o)
    assert status == 0 and [[struct.pack("<d", v) for v in r] for r in got] == \
        [[struct.pack("<d", v) for v in r] for r in ref.scaled(rows, 2.5)]
    lib.nested["f64_list_list"].release(o)
    status, (same,) = lib.call("same", h)
    assert status == 0 and same == h and lib.rc(h) == 2
    lib.nested["f64_list_list"].release(same)
    lib.nested["f64_list_list"].release(h)


def test_rows_are_shared_as_in_the_source_language(nlib):
    lib, ref = nlib.lib, nlib.ref
    ns = lib.nested["int_list_list"]
    h = ns.new()
    r = lib.row("int_list_list", [1, 2])
    assert ns.append(h, r) == 0 and ns.append(h, r) == 0        # one row in two places, as `m = [r, r]`
    assert lib.rc(r) == 3
    assert lib.call("bump", h, 9) == (0, [])                     # the library writes an element of the row
    m = [[1, 2], None]
    m[1] = m[0]
    ref.bump(m, 9)
    assert lib.values("int_list_list", h) == m and lib.row_values("int_list_list", r) == [9, 2]
    other = lib.row("int_list_list", [5])
    assert ns.set(h, -1, other) == 0 and lib.rc(r) == 2 and lib.values("int_list_list", h) == [[9, 2], [5]]
    lib.il.release(other)
    lib.il.release(r)
    ns.release(h)


def test_an_index_out_of_range_is_the_index_error_cpython_raises(nlib):
    lib = nlib.lib
    for kind, ns in lib.nested.items():
        h = lib.new(kind, [[1]])
        rh = ctypes.c_void_p(1)
        assert ns.get(h, 1, ctypes.byref(rh)) == -1 and rh.value is None
        assert lib.error() == ("IndexError", "list index out of range")
        assert ns.get(h, -2, ctypes.byref(rh)) == -1
        assert ns.get(h, -1, ctypes.byref(rh)) == 0 and rh.value
        assert ns.set(h, 1, rh) == -1 and lib.error() == ("IndexError", "list assignment index out of range")
        (lib.il if kind == "int_list_list" else lib.fl).release(rh.value)
        ns.release(h)
    h = lib.new("int_list_list", [])
    assert lib.call("first", h)[0] == -1 and lib.error() == ("IndexError", "list index out of range")
    lib.nested["int_list_list"].release(h)


def test_a_null_handle_is_a_type_error_not_a_crash(nlib):
    lib = nlib.lib
    assert lib.call("total", None)[0] == -1 and lib.error() == ("TypeError", "argument 'm' is a null list handle")
    for kind, ns in lib.nested.items():
        rh = ctypes.c_void_p()
        h = ns.new()
        null_l = ("TypeError", "argument 'l' is a null list handle")
        assert ns.append(None, None) == -1 and lib.error() == null_l
        assert ns.append(h, None) == -1 and lib.error() == ("TypeError", "argument 'row' is a null list handle")
        assert ns.get(None, 0, ctypes.byref(rh)) == -1 and lib.error() == null_l
        assert ns.set(None, 0, None) == -1 and lib.error() == null_l
        assert ns.len(None) == 0 and ns.len(h) == 0
        ns.retain(None)
        ns.release(None)
        ns.release(h)


def test_new_clears_the_error_record(nlib):
    lib = nlib.lib
    lib.call("total", None)
    assert lib.error() is not None
    h = lib.nested["int_list_list"].new()
    assert lib.error() is None and lib.rc(h) == 1
    lib.nested["int_list_list"].release(h)


def test_several_threads_read_one_shared_list_of_lists_at_once(nlib):
    lib, ref = nlib.lib, nlib.ref
    rows = [[i * j for j in range(i % 7)] for i in range(200)]
    h = lib.new("int_list_list", rows)
    want = (ref.total(rows), ref.via_helper(rows))
    bad = []

    def work():
        for _ in range(100):
            for name, w in zip(("total", "via_helper"), want):
                status, (r,) = lib.call(name, h)
                if status != 0 or r != w:
                    bad.append((name, status, r))

    ts = [threading.Thread(target=work) for _ in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert bad == [] and lib.rc(h) == 1
    lib.nested["int_list_list"].release(h)


# --- refusals: no compiler needed ------------------------------------------------------------------------------

WRITES = {
    "store": "m[0] = r",
    "append": "m.append(r)",
    "insert": "m.insert(0, r)",
    "pop": "x = m.pop()",
    "clear": "m.clear()",
    "reverse": "m.reverse()",
    "alias": "e = m\n    e[0] = r",
    "through_a_callee": "helper(m, r)",
    "returned_by_a_callee": "e = same(m)\n    e[0] = r",
}


@pytest.mark.parametrize("name", sorted(WRITES))
def test_an_export_that_writes_its_list_of_lists_parameter_is_refused(tmp_path, name):
    src = write(tmp_path, f'''
def helper(e: list[list[float]], r: list[float]) -> None:
    e[0] = r


def same(e: list[list[float]]) -> list[list[float]]:
    return e


def f(m: list[list[float]], r: list[float]) -> None:
    {WRITES[name]}
''')
    with pytest.raises(aot.AotError) as e:
        aot.generate_library(src, exports=["f"], prefix="w")
    rules = [f.rule for f in e.value.findings]
    assert rules == ["aot/library-nested-write"], [aot.format_finding(f) for f in e.value.findings]
    assert "`f`" in e.value.findings[0].message and "`m`" in e.value.findings[0].message


def test_a_row_whose_length_the_library_changes_is_a_write(tmp_path):
    src = write(tmp_path, '''
def f(m: list[list[float]]) -> None:
    r = m[0]
    r.append(1.0)
''')
    with pytest.raises(aot.AotError) as e:
        aot.generate_library(src, exports=["f"], prefix="w")
    assert [f.rule for f in e.value.findings] == ["aot/library-nested-write"]
    assert "the length of one of its rows changes" in e.value.findings[0].message


def test_a_big_capable_row_that_changes_length_is_refused_before_the_c_compiler(tmp_path):
    src = write(tmp_path, '''
def f(n: int) -> list[list[int]]:
    out: list[list[int]] = []
    out.append([i for i in range(n)])
    return out
''')
    with pytest.raises(aot.AotError) as e:
        aot.generate_library(src, exports=["f"], prefix="w")
    assert [f.rule for f in e.value.findings] == ["aot/library-resize"]
    assert "`f`" in e.value.findings[0].message and "tier T" in e.value.findings[0].message


def test_a_list_of_str_lists_crosses_since_the_str_abi(tmp_path):
    """It was aot/library-str until ABI version 5 (test_aot_lib_str.py calls it)."""
    src = write(tmp_path, '''
def f(m: list[list[str]]) -> int:
    return len(m)
''')
    _, _, d = aot.generate_library(src, exports=["f"], prefix="w")
    assert d["nested_lists"]["str_list_list"]["row"] == "str_list" and "str_list" in d["lists"]


def test_a_row_passed_to_a_helper_that_only_reads_it_is_not_a_write(tmp_path):
    src = write(tmp_path, '''
def rowsum(r: list[float]) -> float:
    s = 0.0
    for v in r:
        s += v
    return s


def f(m: list[list[float]]) -> float:
    s = 0.0
    for row in m:
        s += rowsum(row)
    return s + rowsum(m[0])
''')
    _, _, d = aot.generate_library(src, exports=["f"], prefix="w")
    assert d["functions"][0]["params"] == [{"name": "m", "type": "f64_list_list"}]


def test_a_row_passed_to_a_helper_that_resizes_it_is_a_write(tmp_path):
    src = write(tmp_path, '''
def grow(r: list[float]) -> None:
    r.append(1.0)


def f(m: list[list[float]]) -> None:
    grow(m[0])
''')
    with pytest.raises(aot.AotError) as e:
        aot.generate_library(src, exports=["f"], prefix="w")
    assert [f.rule for f in e.value.findings] == ["aot/library-nested-write"]
    assert "passed to `grow`" in e.value.findings[0].message
