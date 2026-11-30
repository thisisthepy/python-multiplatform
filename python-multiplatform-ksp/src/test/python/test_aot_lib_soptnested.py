"""AOT library output: `list[list[str | None]]` across the library boundary (ABI version 6, #443).

The handle `<p>_str_opt_list_list`, rows `<p>_str_opt_list` (test_aot_lib_stropt.py), with the functions of the other
lists of lists (test_aot_lib_nested.py): new, append, len, get, set, retain, release. Read-only rows as for
`str_list_list` (aot/library-nested-write). The consumer is ctypes, compared with the SAME source run by CPython.
Chosen by the agent as the next 1.0 step of #443 after dict[str, str]; the shape follows the leader's decision of
2026-11-30 for str | None, the names are agent proposals; not owner-confirmed.
"""
import ctypes
import importlib.util
import json
from types import SimpleNamespace

import pytest

from typedpython import aot
from typedpython.aot import cc, library
from test_aot_lib_dict import need_cc, write

PREFIX = "on"
VP = ctypes.c_void_p
KIND = "str_opt_list_list"

ONLIB = '''
def present(m: list[list[str | None]]) -> int:
    n = 0
    for row in m:
        for s in row:
            if s is not None:
                n += len(s)
    return n


def holes(n: int) -> list[list[str | None]]:
    out: list[list[str | None]] = []
    for i in range(n):
        row: list[str | None] = []
        for j in range(i + 1):
            row.append(None if j % 2 == 1 else "r" + str(i) + str(j))
        out.append(row)
    return out


def same(m: list[list[str | None]]) -> list[list[str | None]]:
    return m


def cell(m: list[list[str | None]], i: int, j: int) -> str | None:
    return m[i][j]
'''
EXPORTS = ["present", "holes", "same", "cell"]


def _ref(path):
    spec = importlib.util.spec_from_file_location("onlib_ref", str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Lib:
    def __init__(self, path, desc):
        c = self.cdll = ctypes.CDLL(str(path))
        self.desc = desc
        nl = desc["nested_lists"][KIND]
        self.nl = SimpleNamespace(**{k: getattr(c, nl[k]) for k in ("new", "append", "len", "get", "release")})
        self.nl.new.restype, self.nl.new.argtypes = VP, []
        self.nl.append.restype, self.nl.append.argtypes = ctypes.c_int, [VP, VP]
        self.nl.len.restype, self.nl.len.argtypes = ctypes.c_int64, [VP]
        self.nl.get.restype, self.nl.get.argtypes = ctypes.c_int, [VP, ctypes.c_int64, ctypes.POINTER(VP)]
        self.nl.release.restype, self.nl.release.argtypes = None, [VP]
        sl = desc["lists"]["str_opt_list"]
        self.sl = SimpleNamespace(**{k: getattr(c, sl[k]) for k in ("new", "len", "get", "set", "release")})
        self.sl.new.restype, self.sl.new.argtypes = VP, [ctypes.c_int64]
        self.sl.len.restype, self.sl.len.argtypes = ctypes.c_int64, [VP]
        self.sl.get.restype = ctypes.c_int
        self.sl.get.argtypes = [VP, ctypes.c_int64, ctypes.POINTER(VP), ctypes.POINTER(ctypes.c_int64)]
        self.sl.set.restype, self.sl.set.argtypes = ctypes.c_int, [VP, ctypes.c_int64, ctypes.c_char_p, ctypes.c_int64]
        self.sl.release.restype, self.sl.release.argtypes = None, [VP]
        self.free = getattr(c, desc["runtime"]["free"])
        self.free.restype, self.free.argtypes = None, [VP]
        self.fn = {f["name"]: getattr(c, f["symbol"]) for f in desc["functions"]}

    def row(self, items):
        h = self.sl.new(len(items))
        for i, s in enumerate(items):
            b = None if s is None else s.encode("utf-8")
            assert self.sl.set(h, i, b, 0 if b is None else len(b)) == 0
        return h

    def row_items(self, h):
        out = []
        for i in range(self.sl.len(h)):
            p, n = VP(), ctypes.c_int64(-1)
            assert self.sl.get(h, i, ctypes.byref(p), ctypes.byref(n)) == 0
            if p.value is None:
                assert n.value == 0
                out.append(None)
            else:
                out.append(ctypes.string_at(p.value, n.value).decode("utf-8"))
                self.free(p)
        return out

    def build(self, rows):
        m = self.nl.new()
        for r in rows:
            h = self.row(r)
            assert self.nl.append(m, h) == 0
            self.sl.release(h)
        return m

    def rows(self, m):
        out = []
        for i in range(self.nl.len(m)):
            h = VP()
            assert self.nl.get(m, i, ctypes.byref(h)) == 0
            out.append(self.row_items(h.value))
            self.sl.release(h.value)
        return out


@pytest.fixture(scope="module")
def onlib(tmp_path_factory):
    need_cc()
    tmp = tmp_path_factory.mktemp("onlib")
    src = write(tmp, ONLIB, "onlib")
    c_text, header, description = aot.generate_library(src, exports=EXPORTS, prefix=PREFIX)
    path = cc.compile_library(c_text, tmp / "out", library.library_file_name(PREFIX))
    return SimpleNamespace(lib=Lib(path, json.loads(json.dumps(description))), ref=_ref(src), header=header,
                           description=description)


def test_the_description_and_the_header_name_the_kind(onlib):
    d, h = onlib.description, onlib.header
    assert d["abi_version"] == 6 and KIND in library.VOCABULARY
    types = {f["name"]: ([p["type"] for p in f["params"]], f["returns"]) for f in d["functions"]}
    assert types["present"] == ([KIND], ["i64"])
    assert types["holes"] == (["i64"], [KIND])
    assert types["cell"] == ([KIND, "i64", "i64"], ["str_opt"])
    assert d["nested_lists"][KIND] == {"row": "str_opt_list", **{op: f"on_{KIND}_{op}" for op in (
        "new", "append", "len", "get", "set", "retain", "release")}}
    assert "str_opt_list" in d["lists"]
    assert f"ON_API int on_{KIND}_get(const on_{KIND} *l, int64_t i, on_str_opt_list **row);" in h


ROWS = [["a", None, "é"], [], [None], ["日本", "", "x\x00y", None]]


def test_a_caller_built_list_is_read_as_cpython_reads_it(onlib):
    lib, ref = onlib.lib, onlib.ref
    m = lib.build(ROWS)
    out = ctypes.c_int64()
    assert lib.fn["present"](VP(m), ctypes.byref(out)) == 0 and out.value == ref.present(ROWS)
    f = lib.fn["cell"]
    f.restype = ctypes.c_int
    f.argtypes = [VP, ctypes.c_int64, ctypes.c_int64, ctypes.POINTER(VP), ctypes.POINTER(ctypes.c_int64)]
    for i, r in enumerate(ROWS):
        for j, want in enumerate(r):
            p, n = VP(), ctypes.c_int64(-1)
            assert f(m, i, j, ctypes.byref(p), ctypes.byref(n)) == 0
            if want is None:
                assert p.value is None and n.value == 0
            else:
                assert ctypes.string_at(p.value, n.value).decode("utf-8") == want
                lib.free(p)
    lib.nl.release(m)


@pytest.mark.parametrize("n", [0, 1, 4])
def test_a_returned_list_has_the_rows_and_holes_cpython_gives(onlib, n):
    lib, ref = onlib.lib, onlib.ref
    out = VP()
    assert lib.fn["holes"](ctypes.c_int64(n), ctypes.byref(out)) == 0
    assert lib.rows(out.value) == ref.holes(n)
    lib.nl.release(out.value)


def test_a_row_whose_length_the_library_changes_is_a_write(tmp_path):
    src = write(tmp_path, '''
def f(m: list[list[str | None]]) -> int:
    r = m[0]
    r.append(None)
    return len(m)
''')
    with pytest.raises(aot.AotError) as e:
        aot.generate_library(src, exports=["f"], prefix="w")
    assert [f.rule for f in e.value.findings] == ["aot/library-nested-write"]


def test_the_export_refusal_names_every_boundary_type(tmp_path):
    """The aot/export message lists the parameter types of ABI version 6, the VOCABULARY in source spelling."""
    src = write(tmp_path, '''
def f(b: bytes) -> int:
    return len(b)
''')
    with pytest.raises(aot.AotError) as e:
        aot.generate_library(src, exports=["f"], prefix="m")
    msg = e.value.findings[0].message
    for t in ("str | None", "list[str | None]", "list[list[str | None]]", "dict[int, str]", "dict[str, int]",
              "dict[str, float]", "dict[str, bool]", "dict[str, str]", "list[list[str]]"):
        assert t in msg, (t, msg)
