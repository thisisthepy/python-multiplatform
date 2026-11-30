"""AOT library output: `str | None` and `list[str | None]` across the library boundary (ABI version 6, #443).

A `str | None` parameter is `const char *s, int64_t s_len` as a str is, where a NULL pointer with length 0 is None (and
any other pointer, also with length 0, a str: "" is a pointer to no bytes). A `str | None` result is
`char **out, int64_t *out_len`: None is NULL with length 0, a str a block freed with `<p>_free` (NUL-terminated, so ""
is a non-NULL block). `list[str | None]` is the opaque counted handle `<p>_str_opt_list` with the functions of
`<p>_str_list`, where `_new(n)` is `[None] * n` and `_get` / `_set` carry None as NULL. Its items are under the per-list
lock as for list[str]. The consumer is ctypes; every call is compared with the SAME source run by CPython.

The shape is the leader's decision of 2026-11-30 (str | None as a scalar with NULL = None, then list[str | None]), not
owner-confirmed; that it stays inside ABI version 6, and the names and messages, are agent proposals.
"""
import ctypes
import importlib.util
import json
import threading
from types import SimpleNamespace

import pytest

from typedpython import aot
from typedpython.aot import cc, library
from test_aot_lib_dict import need_cc, write

PREFIX = "so"

SOLIB = '''
def label(s: str | None) -> str:
    if s is None:
        return "none"
    return "got " + s


def maybe(n: int) -> str | None:
    if n < 0:
        return None
    return "x" * n


def echo(s: str | None) -> str | None:
    return s


def lone(n: int) -> str | None:
    return "a" + chr(n)


def make(n: int) -> list[str | None]:
    out: list[str | None] = []
    for i in range(n):
        if i % 2 == 1:
            out.append(None)
        else:
            out.append(str(i))
    return out


def nones(xs: list[str | None]) -> int:
    n = 0
    for x in xs:
        if x is None:
            n += 1
    return n


def first(xs: list[str | None]) -> str | None:
    return xs[0]


def put(xs: list[str | None], i: int, s: str | None) -> None:
    xs[i] = s


def same(xs: list[str | None]) -> list[str | None]:
    return xs


if __name__ == "__main__":
    print(label(maybe(2)))
'''
EXPORTS = ["label", "maybe", "echo", "lone", "make", "nones", "first", "put", "same"]
VP = ctypes.c_void_p
CT = {"i64": ctypes.c_int64, "f64": ctypes.c_double, "bool": ctypes.c_uint8, "str_opt_list": VP}
STRS = ("str", "str_opt")


class SOLib:
    def __init__(self, path, desc):
        self.desc = desc
        self.cdll = ctypes.CDLL(str(path))
        self.fn = {}
        for f in desc["functions"]:
            c = getattr(self.cdll, f["symbol"])
            c.restype = ctypes.c_int
            args = []
            for p in f["params"]:
                args += [ctypes.c_char_p, ctypes.c_int64] if p["type"] in STRS else [CT[p["type"]]]
            for t in f["returns"]:
                args += ([ctypes.POINTER(VP), ctypes.POINTER(ctypes.c_int64)] if t in STRS
                         else [ctypes.POINTER(CT[t])])
            c.argtypes = args
            self.fn[f["name"]] = (c, f)
        self.free = getattr(self.cdll, desc["runtime"]["free"])
        self.free.restype, self.free.argtypes = None, [VP]
        sl = desc["lists"]["str_opt_list"]
        assert sl["element"] == "str_opt"
        self.sl = SimpleNamespace(**{k: getattr(self.cdll, sl[k]) for k in ("new", "len", "get", "set", "retain",
                                                                              "release")})
        self.sl.new.restype, self.sl.new.argtypes = VP, [ctypes.c_int64]
        self.sl.len.restype, self.sl.len.argtypes = ctypes.c_int64, [VP]
        self.sl.get.restype = ctypes.c_int
        self.sl.get.argtypes = [VP, ctypes.c_int64, ctypes.POINTER(VP), ctypes.POINTER(ctypes.c_int64)]
        self.sl.set.restype, self.sl.set.argtypes = ctypes.c_int, [VP, ctypes.c_int64, ctypes.c_char_p, ctypes.c_int64]
        self.sl.retain.restype, self.sl.retain.argtypes = None, [VP]
        self.sl.release.restype, self.sl.release.argtypes = None, [VP]
        self.last = getattr(self.cdll, desc["runtime"]["last_error"])
        self.last.restype = ctypes.c_int
        self.last.argtypes = [ctypes.POINTER(ctypes.c_char_p), ctypes.POINTER(ctypes.c_char_p)]

    def take(self, ptr, n):
        """None for NULL (its length 0); else the str, the block freed."""
        if ptr.value is None:
            assert n.value == 0
            return None
        assert ctypes.string_at(ptr.value + n.value, 1) == b"\0"
        out = ctypes.string_at(ptr.value, n.value)
        self.free(ptr)
        return out.decode("utf-8")

    @staticmethod
    def arg(a):
        if a is None:
            return [None, 0]
        if isinstance(a, tuple):
            return list(a)
        b = a.encode("utf-8") if isinstance(a, str) else a
        return [b, len(b)]

    def new(self, items):
        h = self.sl.new(len(items))
        assert h
        for i, s in enumerate(items):
            assert self.sl.set(h, i, *self.arg(s)) == 0, self.error()
        return h

    def items(self, h):
        out = []
        for i in range(self.sl.len(h)):
            p, n = VP(), ctypes.c_int64(-1)
            assert self.sl.get(h, i, ctypes.byref(p), ctypes.byref(n)) == 0, self.error()
            out.append(self.take(p, n))
        return out

    @staticmethod
    def rc(h):
        return ctypes.c_int64.from_address(h).value

    def call(self, name, *args):
        c, f = self.fn[name]
        cargs = []
        for p, a in zip(f["params"], args):
            cargs += self.arg(a) if p["type"] in STRS else [a]
        outs, refs = [], []
        for t in f["returns"]:
            if t in STRS:
                pair = (VP(), ctypes.c_int64(-1))
                outs.append(pair)
                refs += [ctypes.byref(pair[0]), ctypes.byref(pair[1])]
            else:
                o = CT[t]()
                outs.append(o)
                refs.append(ctypes.byref(o))
        status = c(*cargs, *refs)
        values = []
        for t, o in zip(f["returns"], outs):
            if t not in STRS:
                values.append(o.value)
            elif status == 0:
                values.append(self.take(*o))
            else:
                assert o[0].value is None and o[1].value == 0
                values.append(None)
        return status, values

    def error(self):
        cn, msg = ctypes.c_char_p(), ctypes.c_char_p()
        if self.last(ctypes.byref(cn), ctypes.byref(msg)) != 0:
            return None
        return cn.value.decode("utf-8"), msg.value.decode("utf-8")


def reference(path):
    spec = importlib.util.spec_from_file_location("solib_ref", str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def cpython_error(fn, *args):
    try:
        fn(*args)
    except Exception as e:                                  # noqa: BLE001
        return type(e).__name__, str(e)
    raise AssertionError("no exception")


@pytest.fixture(scope="module")
def solib(tmp_path_factory):
    need_cc()
    tmp = tmp_path_factory.mktemp("solib")
    src = write(tmp, SOLIB, "solib")
    c_text, header, description = aot.generate_library(src, exports=EXPORTS, prefix=PREFIX)
    path = cc.compile_library(c_text, tmp / "out", library.library_file_name(PREFIX))
    return SimpleNamespace(lib=SOLib(path, json.loads(json.dumps(description))), ref=reference(src), c=c_text,
                           header=header, description=description)


def test_the_description_and_the_header_name_the_optional_str_kinds(solib):
    d, h = solib.description, solib.header
    assert d["abi_version"] == 6
    assert "str_opt" in library.VOCABULARY and "str_opt_list" in library.VOCABULARY
    types = {f["name"]: ([p["type"] for p in f["params"]], f["returns"]) for f in d["functions"]}
    assert types["label"] == (["str_opt"], ["str"])
    assert types["maybe"] == (["i64"], ["str_opt"])
    assert types["make"] == (["i64"], ["str_opt_list"])
    assert types["put"] == (["str_opt_list", "i64", "str_opt"], [])
    assert d["runtime"]["free"] == "so_free"
    assert d["lists"]["str_opt_list"] == {"element": "str_opt", **{op: f"so_str_opt_list_{op}" for op in (
        "new", "len", "get", "set", "retain", "release")}}
    assert "typedef struct so_str_opt_list so_str_opt_list;" in h
    assert "SO_API int so_label(const char *p_s, int64_t p_s_len, char **out, int64_t *out_len);" in h
    assert "SO_API so_str_opt_list *so_str_opt_list_new(int64_t n);" in h
    assert ("SO_API int so_str_opt_list_get(const so_str_opt_list *l, int64_t i, char **out, int64_t *out_len);"
            in h)
    assert "SO_API int so_str_opt_list_set(so_str_opt_list *l, int64_t i, const char *s, int64_t s_len);" in h
    assert "None" in h and chr(0x2014) not in h


@pytest.mark.parametrize("s", [None, "", "abc", "日本", "a\x00b"])
def test_none_is_a_null_pointer_and_a_str_is_any_other_pointer(solib, s):
    lib, ref = solib.lib, solib.ref
    assert lib.call("label", s) == (0, [ref.label(s)])
    assert lib.call("echo", s) == (0, [s])


def test_an_empty_str_is_a_pointer_to_no_bytes_not_none(solib):
    lib = solib.lib
    empty = ctypes.create_string_buffer(1)
    assert lib.call("label", (ctypes.cast(empty, ctypes.c_char_p), 0)) == (0, ["got "])
    status, (r,) = lib.call("echo", (ctypes.cast(empty, ctypes.c_char_p), 0))
    assert status == 0 and r == ""


@pytest.mark.parametrize("n", [-1, 0, 3])
def test_a_returned_none_is_null_with_length_zero(solib, n):
    lib, ref = solib.lib, solib.ref
    assert lib.call("maybe", n) == (0, [ref.maybe(n)])


def test_a_null_pointer_with_a_length_or_a_negative_length_is_a_type_error(solib):
    lib = solib.lib
    assert lib.call("label", (None, 2))[0] == -1
    assert lib.error() == ("TypeError", "argument 's' is a null str pointer")
    assert lib.call("label", (b"a", -1))[0] == -1
    assert lib.error() == ("TypeError", "argument 's' has a negative length")


def test_bytes_that_are_not_utf8_are_the_unicode_decode_error_cpython_raises(solib):
    lib = solib.lib
    assert lib.call("echo", b"\xff")[0] == -1
    assert lib.error() == cpython_error(b"\xff".decode, "utf-8")


def test_a_surrogate_result_is_the_unicode_encode_error_cpython_raises(solib):
    lib, ref = solib.lib, solib.ref
    assert lib.call("lone", 0xD800)[0] == -1
    assert lib.error() == cpython_error(lambda: ref.lone(0xD800).encode("utf-8"))


def test_a_list_of_optional_str_goes_in_and_out(solib):
    lib, ref = solib.lib, solib.ref
    status, (h,) = lib.call("make", 5)
    assert status == 0 and lib.rc(h) == 1
    assert lib.items(h) == ref.make(5)
    assert lib.call("nones", h) == (0, [2])
    assert lib.call("first", h) == (0, ["0"])
    lib.sl.release(h)
    items = [None, "", "日本", None, "a\x00b"]
    h = lib.new(items)
    assert lib.items(h) == items
    assert lib.call("nones", h) == (0, [ref.nones(items)])
    assert lib.call("first", h) == (0, [None])
    assert lib.call("put", h, -1, None) == (0, [])
    assert lib.call("put", h, 0, "z") == (0, [])
    assert lib.items(h) == ["z", "", "日本", None, None]
    status, (r,) = lib.call("same", h)
    assert status == 0 and r == h and lib.rc(h) == 2
    lib.sl.release(r)
    lib.sl.release(h)


def test_new_makes_a_list_of_none(solib):
    lib = solib.lib
    h = lib.sl.new(3)
    assert lib.items(h) == [None, None, None] and lib.error() is None
    lib.sl.release(h)


def test_an_index_out_of_range_is_the_index_error_cpython_raises(solib):
    lib, ref = solib.lib, solib.ref
    h = lib.new(["a"])
    assert lib.call("put", h, 3, "x")[0] == -1
    assert lib.error() == cpython_error(ref.put, ["a"], 3, "x")
    p, n = VP(), ctypes.c_int64(-1)
    assert lib.sl.get(h, 5, ctypes.byref(p), ctypes.byref(n)) == -1
    assert lib.error() == ("IndexError", "list index out of range") and p.value is None
    lib.sl.release(h)


def test_threads_set_and_read_one_shared_optional_str_list_at_once(solib):
    lib = solib.lib
    words = [None, "w1-é", "w2-日本", None, "w4"]
    h = lib.new([words[i % len(words)] for i in range(32)])
    bad = []

    def writer(k):
        for j in range(300):
            s = words[(j + k) % len(words)]
            if lib.sl.set(h, (j * 7 + k) % 32, *lib.arg(s)) != 0:
                bad.append("set")

    def reader():
        for _ in range(100):
            status, (r,) = lib.call("nones", h)
            if status != 0 or not 0 <= r <= 32:
                bad.append(("nones", status, r))

    ts = [threading.Thread(target=writer, args=(k,)) for k in range(3)] + [threading.Thread(target=reader)
                                                                         for _ in range(3)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert bad == [] and all(x in words for x in lib.items(h))
    lib.sl.release(h)


# --- refusals: no compiler needed ------------------------------------------------------------------------------

def test_an_export_that_may_change_the_length_of_its_optional_str_list_parameter_is_refused(tmp_path):
    src = write(tmp_path, '''
def f(xs: list[str | None]) -> None:
    xs.append(None)
''')
    with pytest.raises(aot.AotError) as e:
        aot.generate_library(src, exports=["f"], prefix="w")
    assert [f.rule for f in e.value.findings] == ["aot/library-resize"]


def test_a_list_of_lists_of_optional_str_stays_outside(tmp_path):
    src = write(tmp_path, '''
def f(m: list[list[str | None]]) -> int:
    return len(m)
''')
    with pytest.raises(aot.AotError) as e:
        aot.generate_library(src, exports=["f"], prefix="w")
    assert {f.rule for f in e.value.findings} <= {"aot/export", "aot/library-str"}
