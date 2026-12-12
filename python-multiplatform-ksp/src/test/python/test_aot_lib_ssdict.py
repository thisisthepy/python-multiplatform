"""AOT library output: `dict[str, str]` across the library boundary (ABI version 6, #443).

The handle `<p>_dict_str_str`, with the functions of the other str dicts (test_aot_lib_sdict.py): a key and a value
both go in as `const char *s, int64_t s_len` and come out as `char **s, int64_t *s_len`, a copy freed with `<p>_free`.
The consumer is ctypes, compared with the SAME source imported as a plain module. Read-only like the other dicts
(aot/library-dict-write). The kind extends the leader's decision of 2026-11-30 (str dicts, read-only, ABI version 6);
chosen by the agent as the next 1.0 step after #585, not owner-confirmed.
"""
import json
import threading
from types import SimpleNamespace

import pytest

from typedpython import aot
from typedpython.aot import cc, library
from test_aot_lib_dict import need_cc, write
from test_aot_lib_sdict import CT, VP, SDLib, reference, cpython_error
from aot_text_check import cpython_api_uses

PREFIX = "ss"
KIND = "dict_str_str"
CT.setdefault(KIND, VP)

SSLIB = '''
def env(keys: list[str], values: list[str]) -> dict[str, str]:
    d: dict[str, str] = {}
    for i in range(len(keys)):
        d[keys[i]] = values[i]
    return d


def lookup(d: dict[str, str], k: str) -> str:
    return d[k]


def has(d: dict[str, str], k: str) -> bool:
    return k in d


def render(d: dict[str, str]) -> str:
    out = ""
    for k, v in d.items():
        out += k + "=" + v + ";"
    return out


def same(d: dict[str, str]) -> dict[str, str]:
    return d


def upper_keys(d: dict[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for k in d:
        out[k + k] = d[k]
    return out
'''
EXPORTS = ["env", "lookup", "has", "render", "same", "upper_keys"]
WORDS = ["", "a", "é", "日本", "😀", "x\x00y", "it's", 'a"b', "a\nb"]


@pytest.fixture(scope="module")
def sslib(tmp_path_factory):
    need_cc()
    tmp = tmp_path_factory.mktemp("sslib")
    src = write(tmp, SSLIB, "sslib")
    c_text, header, description = aot.generate_library(src, exports=EXPORTS, prefix=PREFIX)
    path = cc.compile_library(c_text, tmp / "out", library.library_file_name(PREFIX))
    return SimpleNamespace(lib=SDLib(path, json.loads(json.dumps(description))), ref=reference(src), c=c_text,
                           header=header, description=description)


def test_the_description_and_the_header_name_the_kind(sslib):
    d, h, c = sslib.description, sslib.header, sslib.c
    assert d["abi_version"] == 7 and KIND in library.VOCABULARY
    types = {f["name"]: ([p["type"] for p in f["params"]], f["returns"]) for f in d["functions"]}
    assert types["env"] == (["str_list", "str_list"], [KIND])
    assert types["lookup"] == ([KIND, "str"], ["str"])
    e = d["dicts"][KIND]
    assert (e["key"], e["value"]) == ("str", "str")
    assert "typedef struct ss_dict_str_str ss_dict_str_str;" in h
    assert ("SS_API int ss_dict_str_str_set(ss_dict_str_str *d, const char *key, int64_t key_len, const char *value, "
            "int64_t value_len);" in h)
    assert ("SS_API int ss_dict_str_str_get(const ss_dict_str_str *d, const char *key, int64_t key_len, char **out, "
            "int64_t *out_len);" in h)
    assert ("SS_API int ss_dict_str_str_next(const ss_dict_str_str *d, int64_t *pos, char **key, int64_t *key_len, "
            "char **value, int64_t *value_len);" in h)
    assert chr(0x2014) not in h
    assert not cpython_api_uses(c) and not cpython_api_uses(h)


def test_a_returned_dict_has_the_items_and_order_cpython_gives(sslib):
    lib, ref = sslib.lib, sslib.ref
    keys, values = WORDS + ["a"], list(reversed(WORDS)) + ["last"]
    hk, hv = lib.str_list(keys), lib.str_list(values)
    status, (h,) = lib.call("env", hk, hv)
    assert status == 0 and lib.items(KIND, h) == list(ref.env(keys, values).items())
    assert lib.call("render", h) == (0, [ref.render(ref.env(keys, values))])
    status, (h2,) = lib.call("upper_keys", h)
    assert status == 0 and lib.items(KIND, h2) == list(ref.upper_keys(ref.env(keys, values)).items())
    for x in (h, h2):
        lib.dicts[KIND].release(x)
    lib.sl.release(hk)
    lib.sl.release(hv)


def test_a_dict_built_by_the_caller_is_read_as_cpython_reads_it(sslib):
    lib, ref = sslib.lib, sslib.ref
    items = [(w, w + "!") for w in WORDS] + [("a", "again")]
    h = lib.new(KIND, items)
    d = dict(items)
    assert lib.items(KIND, h) == list(d.items())
    for w in WORDS:
        assert lib.call("lookup", h, w) == (0, [ref.lookup(d, w)])
        assert lib.call("has", h, w) == (0, [1])
        assert lib.get(KIND, h, w) == (0, d[w])
    assert lib.call("has", h, "zz") == (0, [0])
    status, (same,) = lib.call("same", h)
    assert status == 0 and same == h and lib.rc(h) == 2
    lib.dicts[KIND].release(same)
    lib.dicts[KIND].release(h)


@pytest.mark.parametrize("key", ["zz", "", "日本", "\x00"])
def test_a_missing_key_is_the_key_error_cpython_raises(sslib, key):
    lib, ref = sslib.lib, sslib.ref
    h = lib.new(KIND, [("a", "b")] if key == "" else [("", "b")])
    d = {"a": "b"} if key == "" else {"": "b"}
    status, _ = lib.call("lookup", h, key)
    assert status == -1 and lib.error() == cpython_error(ref.lookup, d, key)
    lib.dicts[KIND].release(h)


@pytest.mark.parametrize("raw", [b"\xff", b"a\xc3", b"\xed\xa0\x80"])
def test_a_key_or_value_that_is_not_utf8_is_refused(sslib, raw):
    lib = sslib.lib
    ns = lib.dicts[KIND]
    h = ns.new()
    assert ns.set(h, raw, len(raw), b"v", 1) == -1 and lib.error()[0] == "UnicodeDecodeError"
    assert ns.set(h, b"k", 1, raw, len(raw)) == -1 and lib.error()[0] == "UnicodeDecodeError"
    assert ns.len(h) == 0
    ns.release(h)


def test_several_threads_read_one_shared_dict_at_once(sslib):
    lib, ref = sslib.lib, sslib.ref
    items = [(f"k{i}", "v" * (i % 7)) for i in range(200)]
    h = lib.new(KIND, items)
    want = ref.render(dict(items))
    bad = []

    def work():
        for _ in range(20):
            if lib.call("render", h) != (0, [want]):
                bad.append(1)

    ts = [threading.Thread(target=work) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not bad and lib.rc(h) == 1
    lib.dicts[KIND].release(h)


def test_an_export_that_writes_its_parameter_is_refused(tmp_path):
    src = write(tmp_path, '''
def f(d: dict[str, str]) -> int:
    d["k"] = "x"
    return 0
''')
    with pytest.raises(aot.AotError) as e:
        aot.generate_library(src, exports=["f"], prefix="w")
    assert [f.rule for f in e.value.findings] == ["aot/library-dict-write"]
