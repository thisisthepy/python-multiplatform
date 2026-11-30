"""AOT library output: dicts with str keys or str values across the library boundary (ABI version 6, #443).

`dict[str, int]`, `dict[str, float]`, `dict[str, bool]` and `dict[int, str]` parameters and results of exported functions,
as the opaque counted handles `<p>_dict_str_i64`, `<p>_dict_str_f64`, `<p>_dict_str_bool` and `<p>_dict_i64_str`, with the
functions of the int-keyed dicts (test_aot_lib_dict.py). A str goes in as `const char *s, int64_t s_len` and comes out as
`char **s, int64_t *s_len`, a copy freed with `<p>_free`, both strictly UTF-8 (test_aot_lib_str.py). The consumer is
ctypes: every exported function is called through the C ABI and compared with the SAME source imported as a plain module.
The reference count of a handle is its first 8 bytes.

As for the int-keyed dicts, an exported function never writes a dict parameter (aot/library-dict-write), so one handle
may be read by several threads at once. The shape is the leader's decision of 2026-11-30 (these four kinds, read-only,
ABI version 6), not owner-confirmed; the names and messages are agent proposals, not owner-confirmed.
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
from aot_text_check import cpython_api_uses

PREFIX = "sd"

SDLIB = '''
def counts(words: list[str]) -> dict[str, int]:
    d: dict[str, int] = {}
    for w in words:
        d[w] = d.get(w, 0) + 1
    return d


def score(d: dict[str, int], w: str) -> int:
    return d[w]


def total(d: dict[str, int]) -> int:
    s = 0
    for k, v in d.items():
        s += len(k) * v
    return s


def same(d: dict[str, int]) -> dict[str, int]:
    return d


def scaled(d: dict[str, float], f: float) -> dict[str, float]:
    out: dict[str, float] = {}
    for k in d:
        out[k] = d[k] * f
    return out


def marks(words: list[str]) -> dict[str, bool]:
    out: dict[str, bool] = {}
    for w in words:
        out[w] = len(w) % 2 == 0
    return out


def has(d: dict[str, bool], w: str) -> bool:
    return w in d


def names(n: int) -> dict[int, str]:
    out: dict[int, str] = {}
    for i in range(n):
        out[i * 3] = "n" + str(i)
    return out


def name_of(d: dict[int, str], k: int) -> str:
    return d[k]


def joined(d: dict[int, str]) -> str:
    out = ""
    for k in d:
        out += d[k] + ","
    return out


def lone(n: int) -> dict[int, str]:
    out: dict[int, str] = {}
    out[1] = "a" + chr(n)
    return out


def big(w: str, n: int) -> dict[str, int]:
    v = 1
    for _ in range(n):
        v *= 2
    d: dict[str, int] = {}
    d[w] = v
    return d


if __name__ == "__main__":
    print(total(counts(["a", "bb"])))
'''
EXPORTS = ["counts", "score", "total", "same", "scaled", "marks", "has", "names", "name_of", "joined", "lone", "big"]
KINDS = {"dict_str_i64": ("str", "i64"), "dict_str_f64": ("str", "f64"), "dict_str_bool": ("str", "bool"),
         "dict_i64_str": ("i64", "str")}
VP = ctypes.c_void_p
CT = {"i64": ctypes.c_int64, "f64": ctypes.c_double, "bool": ctypes.c_uint8, "str_list": VP, **{k: VP for k in KINDS}}


def _in(t):
    return [ctypes.c_char_p, ctypes.c_int64] if t == "str" else [CT[t]]


def _out(t):
    return [ctypes.POINTER(VP), ctypes.POINTER(ctypes.c_int64)] if t == "str" else [ctypes.POINTER(CT[t])]


def _enc(s):
    return s.encode("utf-8") if isinstance(s, str) else s


class SDLib:
    """The library through ctypes, every signature from its description."""

    def __init__(self, path, desc):
        self.desc = desc
        self.cdll = ctypes.CDLL(str(path))
        self.fn = {}
        for f in desc["functions"]:
            c = getattr(self.cdll, f["symbol"])
            c.restype = ctypes.c_int
            c.argtypes = [a for p in f["params"] for a in _in(p["type"])] + [a for t in f["returns"] for a in _out(t)]
            self.fn[f["name"]] = (c, f)
        self.free = getattr(self.cdll, desc["runtime"]["free"])
        self.free.restype, self.free.argtypes = None, [VP]
        self.dicts = {}
        for kind, syms in desc["dicts"].items():
            kt, vt = syms["key"], syms["value"]
            ns = SimpleNamespace(key=kt, value=vt, **{k: getattr(self.cdll, syms[k]) for k in
                                                      ("new", "set", "get", "contains", "next", "len", "retain",
                                                       "release")})
            ns.new.restype, ns.new.argtypes = VP, []
            ns.set.restype, ns.set.argtypes = ctypes.c_int, [VP, *_in(kt), *_in(vt)]
            ns.get.restype, ns.get.argtypes = ctypes.c_int, [VP, *_in(kt), *_out(vt)]
            ns.contains.restype, ns.contains.argtypes = ctypes.c_int, [VP, *_in(kt)]
            ns.next.restype = ctypes.c_int
            ns.next.argtypes = [VP, ctypes.POINTER(ctypes.c_int64), *_out(kt), *_out(vt)]
            ns.len.restype, ns.len.argtypes = ctypes.c_int64, [VP]
            ns.retain.restype, ns.retain.argtypes = None, [VP]
            ns.release.restype, ns.release.argtypes = None, [VP]
            self.dicts[kind] = ns
        sl = desc["lists"]["str_list"]
        self.sl = SimpleNamespace(**{k: getattr(self.cdll, sl[k]) for k in ("new", "set", "release")})
        self.sl.new.restype, self.sl.new.argtypes = VP, [ctypes.c_int64]
        self.sl.set.restype, self.sl.set.argtypes = ctypes.c_int, [VP, ctypes.c_int64, ctypes.c_char_p, ctypes.c_int64]
        self.sl.release.restype, self.sl.release.argtypes = None, [VP]
        self.last = getattr(self.cdll, desc["runtime"]["last_error"])
        self.last.restype = ctypes.c_int
        self.last.argtypes = [ctypes.POINTER(ctypes.c_char_p), ctypes.POINTER(ctypes.c_char_p)]

    def take(self, ptr, n):
        assert ptr.value is not None
        assert ctypes.string_at(ptr.value + n.value, 1) == b"\0"
        out = ctypes.string_at(ptr.value, n.value)
        self.free(ptr)
        return out.decode("utf-8")

    @staticmethod
    def args(t, a):
        if t != "str":
            return [a]
        if isinstance(a, tuple):
            return list(a)
        b = _enc(a)
        return [b, len(b)]

    @staticmethod
    def slots(t):
        if t == "str":
            pair = (VP(), ctypes.c_int64(-1))
            return pair, [ctypes.byref(pair[0]), ctypes.byref(pair[1])]
        o = CT[t]()
        return o, [ctypes.byref(o)]

    def value(self, t, o):
        if t == "str":
            return self.take(*o)
        return bool(o.value) if t == "bool" else o.value

    def new(self, kind, items):
        ns = self.dicts[kind]
        h = ns.new()
        assert h
        for k, v in items:
            assert ns.set(h, *self.args(ns.key, k), *self.args(ns.value, v)) == 0, self.error()
        return h

    def get(self, kind, h, k):
        ns = self.dicts[kind]
        o, refs = self.slots(ns.value)
        status = ns.get(h, *self.args(ns.key, k), *refs)
        return status, (self.value(ns.value, o) if status == 0 else None)

    def items(self, kind, h):
        ns = self.dicts[kind]
        pos, out = ctypes.c_int64(0), []
        while True:
            ko, krefs = self.slots(ns.key)
            vo, vrefs = self.slots(ns.value)
            r = ns.next(h, ctypes.byref(pos), *krefs, *vrefs)
            if r == 0:
                return out
            assert r == 1, self.error()
            out.append((self.value(ns.key, ko), self.value(ns.value, vo)))

    def str_list(self, items):
        h = self.sl.new(len(items))
        for i, s in enumerate(items):
            b = _enc(s)
            assert self.sl.set(h, i, b, len(b)) == 0
        return h

    @staticmethod
    def rc(h):
        return ctypes.c_int64.from_address(h).value

    def call(self, name, *args):
        c, f = self.fn[name]
        cargs = [x for p, a in zip(f["params"], args) for x in self.args(p["type"], a)]
        outs, refs = [], []
        for t in f["returns"]:
            o, r = self.slots(t)
            outs.append(o)
            refs += r
        status = c(*cargs, *refs)
        if status != 0:
            for t, o in zip(f["returns"], outs):
                if t == "str":
                    assert o[0].value is None and o[1].value == 0
            return status, [None for _ in outs]
        return status, [self.value(t, o) if t == "str" else o.value for t, o in zip(f["returns"], outs)]

    def error(self):
        cn, msg = ctypes.c_char_p(), ctypes.c_char_p()
        if self.last(ctypes.byref(cn), ctypes.byref(msg)) != 0:
            return None
        return cn.value.decode("utf-8"), msg.value.decode("utf-8")


def reference(path):
    spec = importlib.util.spec_from_file_location("sdlib_ref", str(path))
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
def sdlib(tmp_path_factory):
    need_cc()
    tmp = tmp_path_factory.mktemp("sdlib")
    src = write(tmp, SDLIB, "sdlib")
    c_text, header, description = aot.generate_library(src, exports=EXPORTS, prefix=PREFIX)
    path = cc.compile_library(c_text, tmp / "out", library.library_file_name(PREFIX))
    return SimpleNamespace(lib=SDLib(path, json.loads(json.dumps(description))), ref=reference(src), c=c_text,
                           header=header, description=description)


def test_the_description_and_the_header_name_the_str_dict_kinds(sdlib):
    d, h, c = sdlib.description, sdlib.header, sdlib.c
    assert d["abi_version"] == 6 and library.ABI_VERSION == 6
    for kind in KINDS:
        assert kind in library.VOCABULARY
    types = {f["name"]: ([p["type"] for p in f["params"]], f["returns"]) for f in d["functions"]}
    assert types["counts"] == (["str_list"], ["dict_str_i64"])
    assert types["score"] == (["dict_str_i64", "str"], ["i64"])
    assert types["scaled"] == (["dict_str_f64", "f64"], ["dict_str_f64"])
    assert types["has"] == (["dict_str_bool", "str"], ["bool"])
    assert types["name_of"] == (["dict_i64_str", "i64"], ["str"])
    assert set(d["dicts"]) == set(KINDS)
    for kind, (kt, vt) in KINDS.items():
        e = d["dicts"][kind]
        assert (e["key"], e["value"]) == (kt, vt)
        assert {k: v for k, v in e.items() if k not in ("key", "value")} == {
            op: f"sd_{kind}_{op}" for op in ("new", "set", "get", "contains", "next", "len", "retain", "release")}
    assert "typedef struct sd_dict_str_i64 sd_dict_str_i64;" in h
    assert "SD_API int sd_dict_str_i64_set(sd_dict_str_i64 *d, const char *key, int64_t key_len, int64_t value);" in h
    assert ("SD_API int sd_dict_str_f64_get(const sd_dict_str_f64 *d, const char *key, int64_t key_len, double *out);"
            in h)
    assert "SD_API int sd_dict_str_bool_contains(const sd_dict_str_bool *d, const char *key, int64_t key_len);" in h
    assert ("SD_API int sd_dict_str_i64_next(const sd_dict_str_i64 *d, int64_t *pos, char **key, int64_t *key_len, "
            "int64_t *value);" in h)
    assert "SD_API int sd_dict_i64_str_set(sd_dict_i64_str *d, int64_t key, const char *value, int64_t value_len);" in h
    assert "SD_API int sd_dict_i64_str_get(const sd_dict_i64_str *d, int64_t key, char **out, int64_t *out_len);" in h
    assert ("SD_API int sd_dict_i64_str_next(const sd_dict_i64_str *d, int64_t *pos, int64_t *key, char **value, "
            "int64_t *value_len);" in h)
    assert "SD_API int sd_counts(sd_str_list *p_words, sd_dict_str_i64 **out);" in h
    assert chr(0x2014) not in h
    assert not cpython_api_uses(c) and not cpython_api_uses(h)


def test_the_int_keyed_kinds_keep_their_names(tmp_path):
    src = write(tmp_path, '''
        def f(d: dict[int, int]) -> int:
            return len(d)
        ''')
    _c, h, d = aot.generate_library(src, exports=["f"], prefix="ik")
    assert d["abi_version"] == 6 and set(d["dicts"]) == {"dict_i64_i64"}
    assert "IK_API int ik_dict_i64_i64_set(ik_dict_i64_i64 *d, int64_t key, int64_t value);" in h


@pytest.mark.parametrize("words", [[], ["a", "bb", "a", "ccc", "bb", "a"], ["é", "日本", "é", "", "😀", "é"],
                                   [f"w{i % 37}" for i in range(300)]])
def test_a_returned_str_keyed_dict_has_the_items_and_the_order_cpython_gives(sdlib, words):
    lib, ref = sdlib.lib, sdlib.ref
    lh = lib.str_list(words)
    status, (h,) = lib.call("counts", lh)
    assert status == 0, lib.error()
    assert lib.rc(h) == 1
    assert lib.items("dict_str_i64", h) == list(ref.counts(words).items())
    assert lib.dicts["dict_str_i64"].len(h) == len(ref.counts(words))
    status, (h2,) = lib.call("marks", lh)
    assert status == 0 and lib.items("dict_str_bool", h2) == list(ref.marks(words).items())
    lib.dicts["dict_str_i64"].release(h)
    lib.dicts["dict_str_bool"].release(h2)
    lib.sl.release(lh)


def test_a_dict_built_by_the_caller_is_read_as_cpython_reads_it(sdlib):
    lib, ref = sdlib.lib, sdlib.ref
    items = [("b", 2), ("日本", 7), ("b", 4), ("", 0), ("q'\"", -9)]
    h = lib.new("dict_str_i64", items)
    expect = dict(items)
    assert lib.items("dict_str_i64", h) == list(expect.items())       # a set of an existing key keeps its place
    status, (r,) = lib.call("total", h)
    assert status == 0 and r == ref.total(expect)
    status, (r,) = lib.call("score", h, "日本")
    assert status == 0 and r == 7
    assert lib.get("dict_str_i64", h, "b") == (0, 4)
    ns = lib.dicts["dict_str_i64"]
    assert ns.contains(h, b"b", 1) == 1 and ns.contains(h, b"bb", 2) == 0 and ns.contains(h, None, 0) == 1
    status, (r2,) = lib.call("same", h)
    assert status == 0 and r2 == h and lib.rc(h) == 2
    ns.release(r2)
    assert lib.rc(h) == 1
    ns.release(h)


@pytest.mark.parametrize("key", ["zz", "", "日本", "it's", 'a"b', "a\nb", "\x00"])
def test_a_missing_str_key_is_the_key_error_cpython_raises(sdlib, key):
    lib, ref = sdlib.lib, sdlib.ref
    h = lib.new("dict_str_i64", [("a", 1)])
    status, _ = lib.call("score", h, key)
    assert status == -1 and lib.error() == cpython_error(ref.score, {"a": 1}, key)
    out = ctypes.c_int64(-12345)
    b = _enc(key)
    assert lib.dicts["dict_str_i64"].get(h, b, len(b), ctypes.byref(out)) == -1
    assert lib.error() == cpython_error(ref.score, {"a": 1}, key) and out.value == -12345
    lib.dicts["dict_str_i64"].release(h)


def test_float_values_keep_their_bits_and_bool_values_their_truth(sdlib):
    lib, ref = sdlib.lib, sdlib.ref
    items = [("a", 0.1), ("b", -0.0), ("c", 1e308), ("d", float("inf")), ("e", 5e-324)]
    h = lib.new("dict_str_f64", items)
    status, (r,) = lib.call("scaled", h, 3.0)
    assert status == 0
    want = list(ref.scaled(dict(items), 3.0).items())
    got = lib.items("dict_str_f64", r)
    assert [k for k, _ in got] == [k for k, _ in want]
    assert [ctypes.c_double(v).value.hex() for _, v in got] == [v.hex() for _, v in want]
    b = lib.new("dict_str_bool", [("x", True), ("y", False)])
    assert lib.call("has", b, "y") == (0, [1]) and lib.call("has", b, "z") == (0, [0])
    assert lib.items("dict_str_bool", b) == [("x", True), ("y", False)]
    for k, x in (("dict_str_f64", h), ("dict_str_f64", r), ("dict_str_bool", b)):
        lib.dicts[k].release(x)


def test_an_int_keyed_dict_of_str_goes_in_and_out(sdlib):
    lib, ref = sdlib.lib, sdlib.ref
    status, (h,) = lib.call("names", 5)
    assert status == 0 and lib.items("dict_i64_str", h) == list(ref.names(5).items())
    assert lib.call("name_of", h, 6) == (0, ["n2"])
    status, _ = lib.call("name_of", h, 7)
    assert status == -1 and lib.error() == cpython_error(ref.name_of, ref.names(5), 7)
    assert lib.call("joined", h) == (0, [ref.joined(ref.names(5))])
    lib.dicts["dict_i64_str"].release(h)
    items = [(2 ** 62, "日本"), (-1, ""), (2 ** 62, "x\x00y")]
    h = lib.new("dict_i64_str", items)
    assert lib.items("dict_i64_str", h) == list(dict(items).items())
    assert lib.get("dict_i64_str", h, -1) == (0, "")
    assert lib.call("joined", h) == (0, [ref.joined(dict(items))])
    lib.dicts["dict_i64_str"].release(h)


@pytest.mark.parametrize("raw", [b"\xff", b"a\xc3", b"\xed\xa0\x80", b"\xc0\x80"])
def test_a_key_or_value_that_is_not_utf8_is_the_unicode_decode_error_cpython_raises(sdlib, raw):
    lib = sdlib.lib
    want = cpython_error(raw.decode, "utf-8")
    h = lib.new("dict_str_i64", [("a", 1)])
    ns = lib.dicts["dict_str_i64"]
    assert ns.set(h, raw, len(raw), 5) == -1 and lib.error() == want
    assert ns.get(h, raw, len(raw), ctypes.byref(ctypes.c_int64())) == -1 and lib.error() == want
    assert ns.contains(h, raw, len(raw)) == -1 and lib.error() == want
    assert lib.call("score", h, raw)[0] == -1 and lib.error() == want
    assert lib.items("dict_str_i64", h) == [("a", 1)]
    ns.release(h)
    s = lib.new("dict_i64_str", [])
    assert lib.dicts["dict_i64_str"].set(s, 1, raw, len(raw)) == -1 and lib.error() == want
    assert lib.dicts["dict_i64_str"].len(s) == 0
    lib.dicts["dict_i64_str"].release(s)


@pytest.mark.parametrize("cp", [0xD800, 0xDFFF])
def test_a_surrogate_value_is_the_unicode_encode_error_cpython_raises(sdlib, cp):
    lib, ref = sdlib.lib, sdlib.ref
    status, (h,) = lib.call("lone", cp)
    assert status == 0
    want = cpython_error(lambda: ref.lone(cp)[1].encode("utf-8"))
    o, refs = lib.slots("str")
    assert lib.dicts["dict_i64_str"].get(h, 1, *refs) == -1 and lib.error() == want
    assert o[0].value is None and o[1].value == 0
    pos, k = ctypes.c_int64(0), ctypes.c_int64()
    o, refs = lib.slots("str")
    assert lib.dicts["dict_i64_str"].next(h, ctypes.byref(pos), ctypes.byref(k), *refs) == -1
    assert lib.error() == want and pos.value == 1 and o[0].value is None
    assert lib.dicts["dict_i64_str"].next(h, ctypes.byref(pos), ctypes.byref(k), *lib.slots("str")[1]) == 0
    lib.dicts["dict_i64_str"].release(h)


def test_a_value_outside_64_bits_is_the_documented_overflow(sdlib):
    lib = sdlib.lib
    status, (h,) = lib.call("big", "k", 70)
    assert status == 0
    assert lib.get("dict_str_i64", h, "k") == (-1, None)
    assert lib.error() == ("OverflowError", "the value of the dict does not fit in 64 bits")
    pos, ko, kr = ctypes.c_int64(0), *lib.slots("str")
    assert lib.dicts["dict_str_i64"].next(h, ctypes.byref(pos), *kr, ctypes.byref(ctypes.c_int64())) == -1
    assert pos.value == 1 and ko[0].value is None                # nothing to free
    lib.dicts["dict_str_i64"].release(h)


def test_a_null_handle_or_key_pointer_is_a_type_error_not_a_crash(sdlib):
    lib = sdlib.lib
    ns = lib.dicts["dict_str_i64"]
    assert ns.set(None, b"a", 1, 1) == -1 and lib.error() == ("TypeError", "argument 'd' is a null dict handle")
    assert lib.call("score", None, "a")[0] == -1
    assert lib.error() == ("TypeError", "argument 'd' is a null dict handle")
    h = lib.new("dict_str_i64", [])
    assert ns.set(h, None, 3, 1) == -1 and lib.error() == ("TypeError", "argument 'key' is a null str pointer")
    assert ns.set(h, b"a", -1, 1) == -1 and lib.error() == ("TypeError", "argument 'key' has a negative length")
    assert ns.set(h, None, 0, 9) == 0 and lib.items("dict_str_i64", h) == [("", 9)]
    s = lib.new("dict_i64_str", [])
    assert lib.dicts["dict_i64_str"].set(s, 1, None, 2) == -1
    assert lib.error() == ("TypeError", "argument 'value' is a null str pointer")
    ns.release(h)
    lib.dicts["dict_i64_str"].release(s)


def test_new_clears_the_error_record(sdlib):
    lib = sdlib.lib
    lib.call("score", lib.new("dict_str_i64", []), "x")
    assert lib.error() is not None
    h = lib.dicts["dict_str_f64"].new()
    assert lib.error() is None and lib.rc(h) == 1 and lib.dicts["dict_str_f64"].len(h) == 0
    lib.dicts["dict_str_f64"].release(h)


def test_several_threads_read_one_shared_str_keyed_dict_at_once(sdlib):
    lib, ref = sdlib.lib, sdlib.ref
    items = [(f"k{i * 7919 % 1000}", i) for i in range(500)]
    h = lib.new("dict_str_i64", items)
    s = lib.new("dict_i64_str", [(i, f"v{i}") for i in range(200)])
    want = (ref.total(dict(items)), ref.joined({i: f"v{i}" for i in range(200)}))
    bad = []

    def work():
        for i in range(200):
            r = lib.call("total", h)
            if r != (0, [want[0]]):
                bad.append(("total", r))
            r = lib.call("score", h, items[i][0])
            if r != (0, [dict(items)[items[i][0]]]):
                bad.append(("score", r))
            r = lib.call("joined", s)
            if r != (0, [want[1]]):
                bad.append(("joined", r))

    ts = [threading.Thread(target=work) for _ in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert bad == [] and lib.rc(h) == 1 and lib.rc(s) == 1
    lib.dicts["dict_str_i64"].release(h)
    lib.dicts["dict_i64_str"].release(s)


# --- refusals: no compiler needed ------------------------------------------------------------------------------

WRITES = {
    "store": "d[k] = 1",
    "delete": "del d[k]",
    "pop": "d.pop(k)",
    "clear": "d.clear()",
    "alias": "e = d\n    e[k] = 1",
    "through_a_callee": "helper(d, k)",
}


@pytest.mark.parametrize("name", sorted(WRITES))
def test_an_export_that_writes_its_str_keyed_dict_parameter_is_refused(tmp_path, name):
    src = write(tmp_path, f'''
def helper(e: dict[str, int], k: str) -> None:
    e[k] = 2


def f(d: dict[str, int], k: str) -> None:
    {WRITES[name]}
''')
    with pytest.raises(aot.AotError) as e:
        aot.generate_library(src, exports=["f"], prefix="w")
    rules = [f.rule for f in e.value.findings]
    assert rules == ["aot/library-dict-write"], [aot.format_finding(f) for f in e.value.findings]


def test_an_export_that_writes_its_int_keyed_str_dict_parameter_is_refused(tmp_path):
    src = write(tmp_path, '''
def f(d: dict[int, str], k: int) -> None:
    d[k] = "x"
''')
    with pytest.raises(aot.AotError) as e:
        aot.generate_library(src, exports=["f"], prefix="w")
    assert [f.rule for f in e.value.findings] == ["aot/library-dict-write"]


OUTSIDE = {
    "str_str": "d: dict[str, str]) -> int:\n    return len(d)",
    "str_opt_value": "d: dict[int, str | None]) -> int:\n    return len(d)",
    "str_list_value": "d: dict[str, list[int]]) -> int:\n    return len(d)",
    "bool_key": "d: dict[bool, str]) -> int:\n    return len(d)",
}


@pytest.mark.parametrize("name", sorted(OUTSIDE))
def test_a_str_dict_kind_outside_version_6_is_refused(tmp_path, name):
    src = write(tmp_path, f"def f({OUTSIDE[name]}\n")
    with pytest.raises(aot.AotError) as e:
        aot.generate_library(src, exports=["f"], prefix="o")
    assert {f.rule for f in e.value.findings} <= {"aot/export", "aot/library-str"}
