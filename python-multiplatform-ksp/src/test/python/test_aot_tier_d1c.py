"""TypedPython AOT, tier O step 3c (PR-D1c, #443): `__del__` of the elements of containers (docs/design/typedpython-aot.md
6.3.4, rule 6; agent proposal, not owner-confirmed). The order CPython 3.15 releases the elements of a list in is measured
(probe programs, 2026-12-05, 3.15.0rc1 free-threaded): a list releases from the highest index down when it dies, is
cleared, or loses a contiguous slice (`del l[a:b]`, `l[a:b] = m`); an extended slice (step other than 1) releases in
increasing index order; `l[i] = v` and `l[a:b] = m` store first and release after; `pop` and `remove` hand the element out;
a returned tuple releases its highest index first. Every program is differential (status, stdout, last stderr line).

The mutants break one rule at a time (ascending release, ascending contiguous slice release, a list temporary kept until the
function ends) and the corpus must notice. Failure injection (`TPA_FAIL_AT`) and the balance counter prove that every object
built had its `__del__` run once; with TP_SANITIZE=1 the sanitizers stay quiet.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from test_aot_tier_d1a import (PRE, GUARD, assert_same, balanced, detects, run_both, same, source)  # noqa: F401
from test_aot_tier_s1 import _env, _need_cc, _write
from typedpython import aot
from typedpython.aot import emit as emit_mod

BOX = '''
class Box:
    __slots__ = ("items", "n")
    items: list[D]
    n: int

    def __init__(self, items: list[D], n: int) -> None:
        self.items = items
        self.n = n

    def __del__(self) -> None:
        print("del box", self.n)


'''

BODIES_LIST = {
    "die_at_exit": '''
def main() -> None:
    l = [mk("a"), mk("b"), mk("c")]
    print("built", len(l))
''',
    "empty_then_append": '''
def main() -> None:
    l: list[D] = []
    for i in range(4):
        l.append(mk("e" + str(i)))
    print("appended", len(l))
''',
    "clear": '''
def main() -> None:
    l = [mk("a"), mk("b"), mk("c")]
    l.clear()
    print("cleared")
    l.append(mk("d"))
    print("end")
''',
    "pop_statement": '''
def main() -> None:
    l = [mk("a"), mk("b"), mk("c")]
    l.pop()
    print("popped")
    l.pop(0)
    print("popped0")
''',
    "pop_bound": '''
def main() -> None:
    l = [mk("a"), mk("b"), mk("c")]
    x = l.pop()
    print("popped", x.tag())
    y = l.pop(0)
    print("popped0", y.tag())
    x = mk("z")
    print("x rebound")
''',
    "remove_held": '''
def main() -> None:
    a = mk("a")
    l = [a, mk("b")]
    l.remove(a)
    print("removed")
    a = mk("c")
    print("a rebound")
''',
    "remove_last_ref": '''
def main() -> None:
    l = [mk("a"), mk("b"), mk("c")]
    b = l[1]
    l.remove(b)
    print("removed")
    b = mk("z")
    print("b rebound")
''',
    "store_index": '''
def main() -> None:
    l = [mk("a"), mk("b")]
    c = mk("c")
    l[0] = c
    print("stored")
    l[1] = c
    print("stored again")
''',
    "store_same": '''
def main() -> None:
    l = [mk("a"), mk("b")]
    x = l[0]
    l[0] = x
    print("same")
    y = l[1]
    l[0] = y
    print("other", x.tag())
''',
    "del_index": '''
def main() -> None:
    l = [mk("a"), mk("b"), mk("c")]
    del l[1]
    print("deleted 1")
    del l[-1]
    print("deleted last")
''',
    "del_slice": '''
def main() -> None:
    l = [mk("a"), mk("b"), mk("c"), mk("d"), mk("e")]
    del l[1:4]
    print("sliced")
    del l[:]
    print("emptied")
''',
    "del_slice_step": '''
def main() -> None:
    l = [mk("a"), mk("b"), mk("c"), mk("d"), mk("e")]
    del l[::2]
    print("stepped")
    del l[::-1]
    print("backwards")
''',
    "del_slice_step_one": '''
def main() -> None:
    l = [mk("a"), mk("b"), mk("c"), mk("d"), mk("e")]
    del l[0:4:1]
    print("step one")
''',
    "set_slice_empty": '''
def main() -> None:
    l = [mk("a"), mk("b"), mk("c"), mk("d")]
    m: list[D] = []
    l[1:3] = m
    print("replaced")
''',
    "set_slice_items": '''
def main() -> None:
    l = [mk("a"), mk("b"), mk("c"), mk("d"), mk("e")]
    m = [mk("x"), mk("y")]
    l[0:2] = m
    print("replaced")
    m = [mk("n")]
    print("m rebound")
''',
    "set_slice_extended": '''
def main() -> None:
    l = [mk("a"), mk("b"), mk("c"), mk("d"), mk("e")]
    m = [mk("x"), mk("y"), mk("z")]
    l[::2] = m
    print("replaced")
''',
    "insert_reverse": '''
def main() -> None:
    l = [mk("a")]
    l.insert(0, mk("b"))
    l.reverse()
    print("done")
''',
    "extend_named": '''
def main() -> None:
    l = [mk("a")]
    m = [mk("b"), mk("c")]
    l.extend(m)
    print("extended")
    m.clear()
    print("m cleared")
    l.clear()
    print("l cleared")
''',
    "loop_variable": '''
def main() -> None:
    l = [mk("a"), mk("b"), mk("c")]
    for x in l:
        print("it", x.tag())
    print("after loop")
''',
    "loop_clear_inside": '''
def main() -> None:
    l = [mk("a"), mk("b"), mk("c")]
    for x in l:
        l.clear()
        print("cleared", x.tag())
    print("after loop")
''',
    "alias_rebind": '''
def main() -> None:
    l = [mk("a"), mk("b")]
    m = l
    l = [mk("c")]
    print("l rebound")
    m = l
    print("m rebound")
''',
    "slot_order_mixed": '''
def main() -> None:
    a = mk("a")
    l = [mk("l1"), mk("l2")]
    b = mk("b")
    m = [mk("m1")]
    print("built")
''',
    "param_owned_temp": '''
def count(l: list[D]) -> int:
    n = len(l)
    print("counting", n)
    return n


def main() -> None:
    print(count([mk("p"), mk("q")]))
    print("after call")
''',
    "param_local_survives": '''
def count(l: list[D]) -> int:
    return len(l)


def main() -> None:
    l = [mk("a"), mk("b")]
    print(count(l), count(l))
    print("after calls")
''',
    "param_two": '''
def f(a: D, l: list[D], b: D) -> None:
    print("in f", a.tag(), len(l), b.tag())


def main() -> None:
    f(mk("a"), [mk("l1"), mk("l2")], mk("b"))
    print("after")
''',
    "param_rebind_frees": '''
def f(l: list[D]) -> None:
    print("start")
    l = [mk("n")]
    print("rebound")


def main() -> None:
    f([mk("a"), mk("b")])
    print("after")
''',
    "return_list": '''
def build(tag: str) -> list[D]:
    l = [mk(tag + "1"), mk(tag + "2")]
    print("built", tag)
    return l


def main() -> None:
    l = build("x")
    print("got")
    l = build("y")
    print("rebound")
''',
    "return_display": '''
def build() -> list[D]:
    return [mk("a"), mk("b")]


def main() -> None:
    build()
    print("discarded")
    l = build()
    print("kept", len(l))
''',
    "element_chain": '''
def main() -> None:
    l = [D("a", mk("a2")), D("b", D("b2", mk("b3")))]
    print("built")
    l.pop(0)
    print("popped")
''',
    "search_ops": '''
def main() -> None:
    a = mk("a")
    l = [a, mk("b"), a]
    print(a in l, l.index(a), l.count(a), len(l))
    l.remove(a)
    print(len(l))
''',
    "index_read": '''
def main() -> None:
    l = [mk("a"), mk("b")]
    x = l[0]
    l = [mk("c")]
    print("l rebound", x.tag())
    x = l[0]
    print("x rebound")
''',
    "field_list_cascade": '''
def main() -> None:
    b = Box([mk("a"), mk("b")], 1)
    print("built")
    c = Box([mk("c")], 2)
    print("two")
''',
    "field_list_overwrite": '''
def main() -> None:
    b = Box([mk("a"), mk("b")], 1)
    b.items = [mk("c")]
    print("overwritten")
    b.items.append(mk("d"))
    print("appended")
''',
    "field_list_param": '''
def fill(b: Box) -> None:
    b.items.append(mk("n"))
    b.items.pop(0)
    print("filled")


def main() -> None:
    b = Box([mk("a"), mk("b")], 1)
    fill(b)
    print("done")
''',
    "exc_frame_keeps_list": '''
def boom(n: int) -> None:
    l = [mk("x"), mk("y")]
    if n > 0:
        raise ValueError("boom")
    print("no boom")


def main() -> None:
    try:
        boom(1)
    except ValueError:
        print("caught")
    print("after handler")
''',
    "exc_index_error": '''
def main() -> None:
    l = [mk("a"), mk("b")]
    try:
        x = l[5]
    except IndexError:
        print("caught")
    print("after")
''',
    "exc_pop_empty": '''
def main() -> None:
    l: list[D] = []
    a = mk("a")
    try:
        l.pop()
    except IndexError:
        print("caught")
    print("after")
''',
}

BODIES_TUPLE = {
    "tuple_unpack": '''
def pair(a: str, b: str) -> tuple[D, D]:
    return mk(a), mk(b)


def main() -> None:
    x, y = pair("a", "b")
    print("got", x.tag(), y.tag())
    x, y = pair("c", "d")
    print("again")
''',
    "tuple_three_locals": '''
def trio() -> tuple[D, D, D]:
    a = mk("a")
    b = mk("b")
    print("trio built")
    return a, b, mk("c")


def main() -> None:
    p, q, r = trio()
    print("got")
    p, q, r = trio()
    print("end")
''',
    "tuple_with_int": '''
def mixed() -> tuple[int, D]:
    return 7, mk("m")


def main() -> None:
    n, d = mixed()
    print(n, d.tag())
    n, d = mixed()
    print("again")
''',
}

CASES = {**BODIES_LIST, **BODIES_TUPLE}
CASES_FOR_MUTANTS = {n: (BOX + b if "Box" in b else b) for n, b in CASES.items()}


def prog(name: str) -> str:
    body = CASES[name]
    return source(BOX + body) if "Box" in body else source(body)


@pytest.mark.parametrize("name", list(CASES))
def test_corpus_matches_cpython(tmp_path: Path, name: str):
    """Rule 6 of the design: the release order of list and tuple elements, each program built and run beside CPython."""
    nat, py, stats = run_both(tmp_path, prog(name), name, defines=("TPA_DEL_STATS",))
    assert_same(nat, py, name)
    assert balanced(stats), (name, stats)               # every object built had its `__del__` run exactly once


def test_corpus_has_enough_programs():
    assert len(CASES) >= 40


# --- refusals: what is not measured and tested is refused with aot/del-container-op ---------------------------------------

REFUSE_SOURCES = {
    "comprehension": '''
def main() -> None:
    l = [mk("a"), mk("b")]
    m = [x for x in l]
    print(len(m))
''',
    "list_concat": '''
def main() -> None:
    l = [mk("a")]
    m = l + l
    print(len(m))
''',
    "list_repeat": '''
def main() -> None:
    l = [mk("a")]
    l *= 0
    print(len(l))
''',
    "list_copy_slice": '''
def main() -> None:
    l = [mk("a"), mk("b")]
    m = l[0:1]
    print(len(m))
''',
    "list_sort": '''
def main() -> None:
    l = [mk("a"), mk("b")]
    l.sort()
    print(len(l))
''',
    "temp_list_len": '''
def main() -> None:
    print(len([mk("a"), mk("b")]), "x")
''',
    "temp_list_loop": '''
def main() -> None:
    for x in [mk("a"), mk("b")]:
        print(x.tag())
''',
    "loop_rebinds_list": '''
def main() -> None:
    l = [mk("a"), mk("b")]
    for x in l:
        l = [mk("c")]
        print(x.tag())
''',
    "dict_value": '''
def main() -> None:
    d = {1: mk("a"), 2: mk("b")}
    print(len(d))
''',
    "dict_key": '''
def main() -> None:
    d = {mk("a"): 1}
    print(len(d))
''',
    "tuple_local": '''
def main() -> None:
    t = (mk("a"), mk("b"))
    print(len(t))
''',
    "list_of_optional": '''
def main() -> None:
    l: list[D | None] = [mk("a"), None]
    print(len(l))
''',
    "list_in_list": '''
def main() -> None:
    l = [[mk("a")], [mk("b")]]
    print(len(l))
''',
    "tuple_discard": '''
def pair(a: str, b: str) -> tuple[D, D]:
    return mk(a), mk(b)


def main() -> None:
    pair("e", "f")
    print("discarded")
''',
    "del_list": '''
def main() -> None:
    l = [mk("a"), mk("b")]
    del l
    print("deleted")
''',
    "global_list": '''
g = [D("g", None)]


def main() -> None:
    print(len(g))
''',
}

REFUSE_RULES = {
    "comprehension": {"aot/del-container-op"}, "list_concat": {"aot/del-container-op", "aot/front-end", "aot/call"},
    "list_repeat": {"aot/del-container-op", "aot/front-end", "aot/call"},
    "list_copy_slice": {"aot/del-container-op", "aot/front-end", "aot/call"},
    "list_sort": {"aot/del-container-op", "aot/front-end", "aot/call"},
    "temp_list_len": {"aot/del-container-op"}, "temp_list_loop": {"aot/del-container-op"},
    "loop_rebinds_list": {"aot/del-container-op"},
    "dict_value": {"aot/del-container-op", "aot/front-end", "aot/call"},
    "dict_key": {"aot/del-container-op", "aot/front-end", "aot/call", "aot/dict"},
    "tuple_local": {"aot/del-container-op"},
    "list_of_optional": {"aot/del-container-op", "aot/type"},
    "list_in_list": {"aot/del-container-op", "aot/front-end", "aot/call"},
    "global_list": {"aot/del-container-op", "aot/del-global", "aot/constant"},
    "tuple_discard": {"aot/del-container-op", "aot/front-end", "aot/call"},
    "del_list": {"aot/del-container-op", "aot/front-end", "aot/del-statement"},
}


@pytest.mark.parametrize("name", list(REFUSE_SOURCES))
def test_unmeasured_operations_are_refused(tmp_path: Path, name: str):
    src = _write(tmp_path, source(REFUSE_SOURCES[name]), "refused.py")
    with pytest.raises(aot.AotError) as err:
        aot.generate(src)
    rules = {f.rule for f in err.value.findings}
    assert rules & REFUSE_RULES[name], (name, rules)
    hit = next(f for f in err.value.findings if f.rule in REFUSE_RULES[name])
    assert hit.line >= 1 and hit.path.endswith("refused.py")


@pytest.mark.parametrize("name", ["comprehension", "temp_list_len", "temp_list_loop", "loop_rebinds_list"])
def test_container_refusals_carry_the_container_rule(tmp_path: Path, name: str):
    src = _write(tmp_path, source(REFUSE_SOURCES[name]), "refused.py")
    with pytest.raises(aot.AotError) as err:
        aot.generate(src)
    assert "aot/del-container-op" in {f.rule for f in err.value.findings}, name


# --- the C of a program without a finalizer is unchanged ------------------------------------------------------------------

def test_lists_of_a_class_without_a_finalizer_generate_the_same_c(tmp_path: Path):
    src = _write(tmp_path, PRE.replace("    def __del__(self) -> None:\n        print(\"del\", self.name)\n\n", "")
                 + "def main() -> None:\n    l = [mk('a'), mk('b')]\n    l.pop()\n    del l[0:1]\n    print(len(l))\n" + GUARD,
                 "plain.py")
    c = aot.generate(src)
    assert "tpa_del" not in c and ".down" not in c and "->down" not in c


# --- mutants --------------------------------------------------------------------------------------------------------------

def test_mutant_ascending_list_release(tmp_path: Path):
    """A list released from index 0 up (the order of a loop that forgot CPython's) changes every program with a list."""
    names = ["die_at_exit", "clear", "param_owned_temp"]
    bad = 0
    for n in names:
        nat, py, _ = run_both(tmp_path, prog(n), "m_" + n, defines=("TPA_DEL_LIST_UP",))
        bad += not same(nat, py)
    assert bad == len(names)


def test_mutant_ascending_contiguous_slice_release(tmp_path: Path):
    names = ["del_slice", "set_slice_empty"]
    bad = 0
    for n in names:
        nat, py, _ = run_both(tmp_path, prog(n), "m_" + n, defines=("TPA_DEL_SLICE_UP",))
        bad += not same(nat, py)
    assert bad == len(names)


def test_mutant_list_temporary_kept_to_the_end(tmp_path: Path, monkeypatch):
    """A list that arrives as a temporary and is passed on with a count of its own (so that the statement's end, not the callee's
    exit, gives it up) dies after the call instead of in it: the corpus notices."""
    def take(self, slot):
        key = next((c for c, n in self.dslots if n == slot), None)
        if key is None or not key.startswith("[]"):
            return real(self, slot)
        t = self.tmp("tpa_obj_list *", "NULL")
        self.emit(f"{t} = {slot}; tpa_obj_list_retain({t});")
        return t
    real = emit_mod._Fn.take
    monkeypatch.setattr(emit_mod._Fn, "take", take)
    assert detects(tmp_path, ["param_owned_temp", "param_two", "param_rebind_frees"], CASES_FOR_MUTANTS)


# --- failure injection ----------------------------------------------------------------------------------------------------

INJECT = ["die_at_exit", "empty_then_append", "pop_bound", "del_slice", "param_two", "return_list", "field_list_cascade",
          "exc_frame_keeps_list", "tuple_unpack", "tuple_three_locals"]


@pytest.mark.parametrize("name", INJECT)
def test_failure_injection_keeps_every_finalizer_balanced(tmp_path: Path, name: str):
    _need_cc()
    src = _write(tmp_path, prog(name), f"{name}.py")
    exe = aot.build(src, tmp_path / f"{name}_bin", defines=("TPA_DEL_STATS", "TPA_FAIL_AT"))
    for n in range(0, 80):
        env = _env()
        env["TPA_FAIL_AT"] = str(n)
        got = subprocess.run([str(exe)], capture_output=True, env=env, timeout=60)
        assert got.returncode in (0, 1), (name, n, got.returncode, got.stderr[-800:])
        assert b"Sanitizer" not in got.stderr and b"runtime error" not in got.stderr, (n, got.stderr[-800:])
        m = re.search(rb"new=(\d+) freed=(\d+)", got.stderr)
        assert m is None or m.group(1) == m.group(2), (name, n, got.stderr[-300:])
