"""AOT library output: str and list[str] across the library boundary (ABI version 5, #443).

A `str` parameter is `const char *s, int64_t s_len` (UTF-8, decoded strictly: CPython's UnicodeDecodeError), a `str`
result `char **out, int64_t *out_len` (a block the caller frees with `<p>_free`, encoded strictly: a surrogate is
CPython's UnicodeEncodeError), and `list[str]` the opaque counted handle `<p>_str_list` (`_new`, `_len`, `_get` (a
copy), `_set`, `_retain`, `_release`) whose items are under a per-list lock in a library build. The consumer is ctypes,
as in test_aot_lib_dict.py: every exported function is called through the C ABI and compared with the SAME source
imported as a plain module. The reference count of a handle is its first 8 bytes.

The shape is the leader's decision of 2026-11-30 (strict UTF-8 both ways, copies and `<p>_free`, the per-list lock, one
ABI version 5), not owner-confirmed; the names and messages are agent proposals, not owner-confirmed.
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

PREFIX = "sl"

SLIB = '''
def greet(name: str) -> str:
    return "hello, " + name + "!"


def length(s: str) -> int:
    return len(s)


def upper_all(xs: list[str]) -> list[str]:
    return [x.upper() for x in xs]


def joined(xs: list[str], sep: str) -> str:
    return sep.join(xs)


def count_of(xs: list[str], s: str) -> int:
    return xs.count(s)


def lone(n: int) -> str:
    return "ab" + chr(n)


def pair(s: str) -> tuple[int, str]:
    return len(s), s[::-1]


def sort_in_place(xs: list[str]) -> None:
    xs.sort()


def put(xs: list[str], i: int, s: str) -> None:
    xs[i] = s


def words(s: str) -> list[str]:
    return s.split()


def same(xs: list[str]) -> list[str]:
    return xs


def widths(m: list[list[str]]) -> int:
    n = 0
    for row in m:
        for s in row:
            n += len(s)
    return n


def stamp(m: list[list[str]], s: str) -> None:
    r = m[0]
    r[0] = s


def table(n: int) -> list[list[str]]:
    out: list[list[str]] = []
    for i in range(n):
        out.append([str(i), "x" * i])
    return out


if __name__ == "__main__":
    print(greet("x"))
'''
EXPORTS = ["greet", "length", "upper_all", "joined", "count_of", "lone", "pair", "sort_in_place", "put", "words", "same",
           "widths", "stamp", "table"]
CT = {"i64": ctypes.c_int64, "f64": ctypes.c_double, "bool": ctypes.c_uint8, "str_list": ctypes.c_void_p,
      "str_list_list": ctypes.c_void_p}
VP = ctypes.c_void_p


class SLib:
    """The library through ctypes, every signature from its description."""

    def __init__(self, path, desc):
        self.desc = desc
        self.cdll = ctypes.CDLL(str(path))
        self.fn = {}
        for f in desc["functions"]:
            c = getattr(self.cdll, f["symbol"])
            c.restype = ctypes.c_int
            args = []
            for p in f["params"]:
                args += [ctypes.c_char_p, ctypes.c_int64] if p["type"] == "str" else [CT[p["type"]]]
            for t in f["returns"]:
                args += ([ctypes.POINTER(VP), ctypes.POINTER(ctypes.c_int64)] if t == "str"
                         else [ctypes.POINTER(CT[t])])
            c.argtypes = args
            self.fn[f["name"]] = (c, f)
        self.free = getattr(self.cdll, desc["runtime"]["free"])
        self.free.restype, self.free.argtypes = None, [VP]
        sl = desc["lists"]["str_list"]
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
        """The bytes of a str result, the block freed."""
        assert ptr.value is not None
        assert ctypes.string_at(ptr.value + n.value, 1) == b"\0"        # the NUL after the counted bytes
        out = ctypes.string_at(ptr.value, n.value)
        self.free(ptr)
        return out

    def new(self, items):
        h = self.sl.new(len(items))
        assert h
        for i, s in enumerate(items):
            b = s.encode("utf-8", "surrogatepass") if isinstance(s, str) else s
            assert self.sl.set(h, i, b, len(b)) == 0, self.error()
        return h

    def items(self, h):
        out = []
        for i in range(self.sl.len(h)):
            p, n = VP(), ctypes.c_int64()
            assert self.sl.get(h, i, ctypes.byref(p), ctypes.byref(n)) == 0, self.error()
            out.append(self.take(p, n).decode("utf-8"))
        return out

    @staticmethod
    def rc(h):
        return ctypes.c_int64.from_address(h).value

    def call(self, name, *args):
        """args: a str is passed as bytes (encoded here when it is a str); the results decoded where they are str."""
        c, f = self.fn[name]
        cargs = []
        for p, a in zip(f["params"], args):
            if p["type"] == "str":
                if isinstance(a, tuple):
                    cargs += list(a)                    # (pointer, length) as given
                else:
                    b = a.encode("utf-8") if isinstance(a, str) else a
                    cargs += [b, len(b)]
            else:
                cargs.append(a)
        outs, refs = [], []
        for t in f["returns"]:
            if t == "str":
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
            if t != "str":
                values.append(o.value)
            elif status == 0:
                values.append(self.take(*o).decode("utf-8"))
            else:
                assert o[0].value is None and o[1].value == 0          # nothing to free on failure
                values.append(None)
        return status, values

    def error(self):
        cn, msg = ctypes.c_char_p(), ctypes.c_char_p()
        if self.last(ctypes.byref(cn), ctypes.byref(msg)) != 0:
            return None
        return cn.value.decode("utf-8"), msg.value.decode("utf-8")


def reference(path):
    spec = importlib.util.spec_from_file_location("slib_ref", str(path))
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
def slib(tmp_path_factory):
    need_cc()
    tmp = tmp_path_factory.mktemp("slib")
    src = write(tmp, SLIB, "slib")
    c_text, header, description = aot.generate_library(src, exports=EXPORTS, prefix=PREFIX)
    path = cc.compile_library(c_text, tmp / "out", library.library_file_name(PREFIX))
    return SimpleNamespace(lib=SLib(path, json.loads(json.dumps(description))), ref=reference(src), c=c_text,
                           header=header, description=description)


def test_the_description_and_the_header_name_the_str_kinds(slib):
    d, h = slib.description, slib.header
    assert d["abi_version"] == 5 == library.ABI_VERSION
    assert {"str", "str_list"} <= set(library.VOCABULARY)
    types = {f["name"]: ([p["type"] for p in f["params"]], f["returns"]) for f in d["functions"]}
    assert types["greet"] == (["str"], ["str"]) and types["upper_all"] == (["str_list"], ["str_list"])
    assert types["pair"] == (["str"], ["i64", "str"])
    assert d["runtime"]["free"] == "sl_free"
    assert d["lists"]["str_list"] == {
        "element": "str", "new": "sl_str_list_new", "len": "sl_str_list_len", "get": "sl_str_list_get",
        "set": "sl_str_list_set", "retain": "sl_str_list_retain", "release": "sl_str_list_release"}
    assert "SL_API int sl_greet(const char *p_name, int64_t p_name_len, char **out, int64_t *out_len);" in h
    assert "SL_API int sl_pair(const char *p_s, int64_t p_s_len, int64_t *out0, char **out1, int64_t *out1_len);" in h
    assert "SL_API int sl_str_list_get(const sl_str_list *l, int64_t i, char **s, int64_t *s_len);" in h
    assert "SL_API void sl_free(void *p);" in h
    assert "typedef struct sl_str_list sl_str_list;" in h
    assert " * Strings (str, sl_str_list)" in h


def test_a_library_without_str_has_no_free_and_no_str_list(tmp_path):
    src = write(tmp_path, '''
def f(x: int) -> int:
    return x + 1
''')
    c, h, d = aot.generate_library(src, exports=["f"], prefix="nn")
    assert d["abi_version"] == 5 and "free" not in d["runtime"] and "str_list" not in d["lists"]
    assert "nn_free" not in h and "str_list" not in h and "nn_free" not in c


def test_a_str_only_library_has_free_and_no_str_list(tmp_path):
    src = write(tmp_path, '''
def f(s: str) -> int:
    return len(s)
''')
    _, h, d = aot.generate_library(src, exports=["f"], prefix="so")
    assert d["runtime"]["free"] == "so_free" and "str_list" not in d["lists"] and "so_str_list" not in h


@pytest.mark.parametrize("text", ["", "abc", "café", "€ uro", "\U0001F600 x", "a\0b", "ÿ" * 40])
def test_a_str_goes_in_and_out_as_cpython_gives_it(slib, text):
    lib, ref = slib.lib, slib.ref
    assert lib.call("greet", text) == (0, [ref.greet(text)])
    assert lib.call("length", text) == (0, [ref.length(text)])
    assert lib.call("pair", text) == (0, list(ref.pair(text)))
    assert lib.error() is None


@pytest.mark.parametrize("raw", [b"\xff", b"ab\xc3", b"\xe2\x82", b"x\xed\xa0\x80y", b"\xc0\xaf", b"ok\x80"])
def test_bytes_that_are_not_utf8_are_the_unicode_decode_error_cpython_raises(slib, raw):
    lib = slib.lib
    status, values = lib.call("greet", raw)
    assert status == -1 and values == [None]
    assert lib.error() == cpython_error(raw.decode, "utf-8")


@pytest.mark.parametrize("cp", [0xD800, 0xDFFF, 0xDC80])
def test_a_surrogate_in_a_result_is_the_unicode_encode_error_cpython_raises(slib, cp):
    lib, ref = slib.lib, slib.ref
    status, values = lib.call("lone", cp)
    assert status == -1 and values == [None]
    assert lib.error() == cpython_error(ref.lone(cp).encode, "utf-8")
    assert lib.call("lone", 0x41) == (0, ["abA"])


def test_a_null_pointer_is_empty_at_length_zero_and_a_type_error_otherwise(slib):
    lib = slib.lib
    assert lib.call("length", (None, 0)) == (0, [0])
    assert lib.call("length", (None, 3)) == (-1, [0])
    assert lib.error() == ("TypeError", "argument 's' is a null str pointer")
    assert lib.call("length", (b"abc", -1))[0] == -1
    assert lib.error() == ("TypeError", "argument 's' has a negative length")


def test_a_str_list_goes_in_and_out(slib):
    lib, ref = slib.lib, slib.ref
    items = ["a", "Bé", "€", "\U0001F600", ""]
    h = lib.new(items)
    assert lib.items(h) == items
    out = ctypes.c_void_p()
    c, _ = lib.fn["upper_all"]
    assert c(h, ctypes.byref(out)) == 0, lib.error()
    assert lib.items(out.value) == ref.upper_all(items) and lib.rc(out.value) == 1
    lib.sl.release(out.value)
    assert lib.call("joined", h, "-") == (0, [ref.joined(items, "-")])
    assert lib.call("count_of", h, "a") == (0, [1])
    assert lib.rc(h) == 1
    lib.sl.release(h)


def test_a_returned_argument_keeps_its_identity_and_new_makes_empty_strings(slib):
    lib = slib.lib
    h = lib.sl.new(3)
    assert lib.items(h) == ["", "", ""] and lib.sl.len(lib.sl.new(-2)) == 0
    out = ctypes.c_void_p()
    c, _ = lib.fn["same"]
    assert c(h, ctypes.byref(out)) == 0 and out.value == h and lib.rc(h) == 2
    lib.sl.release(out.value)
    lib.sl.release(h)


def test_the_library_writes_the_items_of_a_str_list_argument(slib):
    lib, ref = slib.lib, slib.ref
    items = ["pear", "Apple", "fig", "été", "apple"]
    h = lib.new(items)
    assert lib.call("sort_in_place", h) == (0, [])
    assert lib.items(h) == sorted(items)
    assert lib.call("put", h, -1, "z€") == (0, [])
    expect = sorted(items)
    ref.put(expect, -1, "z€")
    assert lib.items(h) == expect
    lib.sl.release(h)


def test_an_index_out_of_range_is_the_index_error_cpython_raises(slib):
    lib = slib.lib
    h = lib.new(["a"])
    p, n = ctypes.c_void_p(), ctypes.c_int64()
    assert lib.sl.get(h, 1, ctypes.byref(p), ctypes.byref(n)) == -1 and p.value is None
    assert lib.error() == ("IndexError", "list index out of range")
    assert lib.sl.set(h, -2, b"x", 1) == -1
    assert lib.error() == ("IndexError", "list assignment index out of range")
    assert lib.call("put", h, 5, "x")[0] == -1
    assert lib.error() == cpython_error(slib.ref.put, ["a"], 5, "x")
    assert lib.sl.set(h, 0, b"\xff", 1) == -1
    assert lib.error() == cpython_error(b"\xff".decode, "utf-8")
    assert lib.items(h) == ["a"]
    lib.sl.release(h)


def test_a_null_str_list_handle_is_a_type_error_not_a_crash(slib):
    lib = slib.lib
    assert lib.call("count_of", None, "a")[0] == -1
    assert lib.error() == ("TypeError", "argument 'xs' is a null list handle")
    p, n = ctypes.c_void_p(), ctypes.c_int64()
    assert lib.sl.get(None, 0, ctypes.byref(p), ctypes.byref(n)) == -1
    assert lib.error() == ("TypeError", "argument 'l' is a null list handle")
    assert lib.sl.set(None, 0, b"", 0) == -1 and lib.sl.len(None) == 0
    lib.sl.release(None)


def test_words_returns_a_fresh_list(slib):
    lib, ref = slib.lib, slib.ref
    out = ctypes.c_void_p()
    c, _ = lib.fn["words"]
    text = " a  bé € "
    b = text.encode()
    assert c(b, len(b), ctypes.byref(out)) == 0
    assert lib.items(out.value) == ref.words(text) and lib.rc(out.value) == 1
    lib.sl.release(out.value)


def test_threads_set_and_read_one_shared_str_list_at_once(slib):
    """Writers replace items (each a fresh, freed-on-replace string) while readers count, join and sort a copy of the
    same handle: with the per-list lock no reader sees a freed item (a crash or garbage here without it)."""
    lib = slib.lib
    words = [f"w{i}-é€" * 3 for i in range(8)]
    h = lib.new(words * 4)
    errors = []

    def writer(k):
        for j in range(400):
            s = words[(j + k) % len(words)].encode()
            if lib.sl.set(h, (j * 7 + k) % 32, s, len(s)) != 0:
                errors.append(("set", lib.error()))

    def reader():
        for _ in range(200):
            status, (n,) = lib.call("count_of", h, words[0])
            if status != 0 or not 0 <= n <= 32:
                errors.append(("count", n))
            status, (text,) = lib.call("joined", h, ",")
            if status != 0 or sorted(set(text.split(","))) > sorted(words):
                errors.append(("join", text[:40]))

    ts = [threading.Thread(target=writer, args=(k,)) for k in range(3)] + [threading.Thread(target=reader)
                                                                           for _ in range(3)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert errors == []
    assert set(lib.items(h)) <= set(words) and lib.rc(h) == 1
    lib.sl.release(h)


@pytest.mark.parametrize("body", ["xs.append('a')", "xs.pop()", "xs.clear()", "ys = xs\n    ys.append('a')",
                                  "grow(xs)", "m = [xs]\n    m[0].append('a')"])
def test_an_export_that_may_change_the_length_of_its_str_list_parameter_is_refused(tmp_path, body):
    src = write(tmp_path, f'''
def grow(ys: list[str]) -> None:
    ys.append("b")


def f(xs: list[str]) -> int:
    {body}
    return len(xs)
''')
    with pytest.raises(aot.AotError) as e:
        aot.generate_library(src, exports=["f"], prefix="rz")
    assert [f.rule for f in e.value.findings] == ["aot/library-resize"], e.value.findings


def test_a_str_list_built_and_returned_may_grow_inside(tmp_path):
    src = write(tmp_path, '''
def f(n: int) -> list[str]:
    out: list[str] = []
    for i in range(n):
        out.append(str(i))
    return out
''')
    _, _, d = aot.generate_library(src, exports=["f"], prefix="gr")
    assert d["functions"][0]["returns"] == ["str_list"]


def test_a_str_row_whose_length_the_library_changes_is_a_write(tmp_path):
    src = write(tmp_path, '''
def f(m: list[list[str]]) -> int:
    r = m[0]
    r.append("x")
    return len(m)
''')
    with pytest.raises(aot.AotError) as e:
        aot.generate_library(src, exports=["f"], prefix="ls")
    assert [f.rule for f in e.value.findings] == ["aot/library-nested-write"]


def test_a_list_of_str_lists_goes_in_and_out_with_its_rows_shared(slib):
    lib, ref = slib.lib, slib.ref
    d = slib.description
    assert d["nested_lists"]["str_list_list"] == {
        "row": "str_list", **{op: f"sl_str_list_list_{op}" for op in ("new", "append", "len", "get", "set", "retain",
                                                                       "release")}}
    assert "SL_API int sl_str_list_list_get(const sl_str_list_list *l, int64_t i, sl_str_list **row);" in slib.header
    c = lib.cdll
    new, append, get, release = (getattr(c, f"sl_str_list_list_{n}") for n in ("new", "append", "get", "release"))
    new.restype, new.argtypes = VP, []
    append.restype, append.argtypes = ctypes.c_int, [VP, VP]
    get.restype, get.argtypes = ctypes.c_int, [VP, ctypes.c_int64, ctypes.POINTER(VP)]
    release.restype, release.argtypes = None, [VP]
    rows = [["a", "\u00e9"], [], ["\U0001F600"]]
    m = new()
    for r in rows:
        h = lib.new(r)
        assert append(m, h) == 0
        lib.sl.release(h)
    assert lib.call("widths", m) == (0, [ref.widths(rows)])
    assert lib.call("stamp", m, "z") == (0, [])
    ref.stamp(rows, "z")
    rh = VP()
    assert get(m, 0, ctypes.byref(rh)) == 0 and lib.items(rh.value) == rows[0]
    lib.sl.release(rh.value)
    out = VP()
    fn, _ = lib.fn["table"]
    assert fn(3, ctypes.byref(out)) == 0, lib.error()
    got = []
    for i in range(3):
        assert get(out.value, i, ctypes.byref(rh)) == 0
        got.append(lib.items(rh.value))
        lib.sl.release(rh.value)
    assert got == ref.table(3) and lib.rc(out.value) == 1
    release(out.value)
    release(m)


def test_an_optional_str_stays_outside_the_boundary(tmp_path):
    src = write(tmp_path, '''
def f(s: str | None) -> int:
    return 0 if s is None else len(s)
''')
    with pytest.raises(aot.AotError) as e:
        aot.generate_library(src, exports=["f"], prefix="op")
    assert [f.rule for f in e.value.findings] == ["aot/export"]
