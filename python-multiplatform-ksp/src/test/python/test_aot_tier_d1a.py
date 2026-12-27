"""TypedPython AOT, tier O step 3a (PR-D1a, #443): acyclic `__del__`, normal control flow (docs/design/typedpython-aot.md
6.3.4; agent proposal, not owner-confirmed). The binary calls `__del__` at the same points, in the same order, as
CPython, or the build refuses the program (principle 1).

Every program is differential: built with the AOT mode and run beside the reference CPython; the exit status, standard
output (bytes) and the last line of standard error are compared. `__del__` prints, so the order of the finalizers is
what the tests observe. Written beside the implementation, not before it: the first run of each program after it was
written was the check that CPython 3.15 does what the design says (the rules measured are in the design section).

The mutant tests break one release rule at a time (forward local order, statement-end temporaries, borrowed field
elision, deferral past a depth, groups released at the raise) and require the corpus to notice.
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from test_aot_tier_s1 import _env, _last, _need_cc, _write
from typedpython import aot
from typedpython.aot import classes as classes_mod
from typedpython.aot import delplan
from typedpython.aot import emit as emit_mod

REPO = Path(__file__).resolve().parents[4]

PRE = '''
class D:
    __slots__ = ("name", "next")
    name: str
    next: "D | None"

    def __init__(self, name: str, next: "D | None") -> None:
        self.name = name
        self.next = next

    def __del__(self) -> None:
        print("del", self.name)

    def tag(self) -> str:
        return self.name


def mk(name: str) -> D:
    return D(name, None)


'''

GUARD = '''

if __name__ == "__main__":
    main()
'''


def source(body: str) -> str:
    return (PRE if "class D" not in body else "") + body + GUARD


def run_both(tmp_path: Path, src_text: str, name: str = "prog", defines: tuple[str, ...] = (), env: dict | None = None):
    """Build `src_text` as an AOT binary and run it beside CPython: (native result, CPython result, the stats line)."""
    _need_cc()
    src = _write(tmp_path, src_text, f"{name}.py")
    exe = aot.build(src, tmp_path / f"{name}_bin", defines=defines)
    nat = subprocess.run([str(exe)], capture_output=True, env=env or _env(), timeout=120)
    py = subprocess.run([sys.executable, str(src)], capture_output=True, timeout=120)
    stats = [x for x in nat.stderr.splitlines() if x.startswith(b"tpa_del:")]
    nat.stderr = b"\n".join(x for x in nat.stderr.splitlines() if not x.startswith(b"tpa_del:"))
    return nat, py, stats


def same(nat, py) -> bool:
    return nat.returncode == py.returncode and nat.stdout == py.stdout and _last(nat.stderr) == _last(py.stderr)


def assert_same(nat, py, what: str = "") -> None:
    assert nat.returncode == py.returncode, (what, nat.returncode, py.returncode, nat.stderr[-800:])
    assert nat.stdout == py.stdout, (what, nat.stdout[-1500:], py.stdout[-1500:])
    assert _last(nat.stderr) == _last(py.stderr), (what, nat.stderr[-800:], py.stderr[-800:])


def balanced(stats: list[bytes]) -> bool:
    if not stats:
        return True                                  # no object with a finalizer was ever built
    m = re.search(rb"new=(\d+) freed=(\d+)", stats[0])
    return m is not None and m.group(1) == m.group(2)


BODIES_NORMAL = {
    "rebind": '''
def main() -> None:
    a = mk("a")
    print("one")
    a = mk("b")
    print("two")
    a = mk("c")
    print("end")
''',
    "rebind_reads_owner": '''
class Box:
    __slots__ = ("d",)
    d: "D | None"

    def __init__(self, d: "D | None") -> None:
        self.d = d


def main() -> None:
    a = mk("a")
    b = a
    a = mk("c")
    print("rebound a, b still holds", b.tag())
    b = a
    print("after b")
''',
    "field_overwrite": '''
class Box:
    __slots__ = ("d",)
    d: "D | None"

    def __init__(self, d: "D | None") -> None:
        self.d = d


def main() -> None:
    a = Box(mk("x"))
    print("built")
    a.d = mk("y")
    print("overwritten")
    a.d = None
    print("cleared")
''',
    "field_alias_survives": '''
class Box:
    __slots__ = ("d",)
    d: "D | None"

    def __init__(self, d: "D | None") -> None:
        self.d = d


def main() -> None:
    a = Box(mk("x"))
    b: D | None = a.d
    a.d = None
    print("a.d cleared, b still holds it")
    b = None
    print("end")
''',
    "exit_order": '''
def f(p: D, q: D) -> None:
    x = mk("x")
    y = mk("y")
    z = mk("z")
    print("in f", p.tag(), q.tag(), x.tag(), y.tag(), z.tag())


def main() -> None:
    f(mk("p"), mk("q"))
    print("after f")
''',
    "exit_order_late_local": '''
def f(flag: int) -> None:
    a = mk("a")
    if flag > 0:
        b = mk("b")
        c = mk("c")
        print("deep", b.tag(), c.tag())
    d = mk("d")
    print("end of f", a.tag(), d.tag())


def main() -> None:
    f(1)
    print("--")
    f(0)
''',
    "loop_variable": '''
def main() -> None:
    for i in range(3):
        x = mk(str(i))
        print("iter", i, x.tag())
    print("after loop")
''',
    "return_value": '''
def make() -> D:
    a = mk("a")
    r = mk("r")
    b = mk("b")
    return r


def main() -> None:
    v = make()
    print("got", v.tag())
''',
    "return_param": '''
def same(d: D) -> D:
    t = mk("t")
    return d


def main() -> None:
    v = same(mk("arg"))
    print("got", v.tag())
    v = same(mk("arg2"))
    print("rebound")
''',
    "arg_temp_order": '''
def g(a: D, b: D) -> None:
    print("g", a.tag(), b.tag())


def main() -> None:
    g(mk("p"), mk("q"))
    print("after")
''',
    "arg_rebind_frees_temp": '''
def g(a: D) -> None:
    a = mk("replacement")
    print("g rebound the parameter")


def main() -> None:
    g(mk("temp"))
    print("after")
''',
    "arg_in_print": '''
def size(d: D) -> int:
    return len(d.name)


def main() -> None:
    print(size(mk("temp")))
    x = mk("named")
    print(size(x), "again")
    print("end")
''',
    "arg_named_stays": '''
def g(a: D) -> None:
    print("g", a.tag())


def main() -> None:
    x = mk("x")
    g(x)
    g(x)
    print("still alive", x.tag())
''',
    "method_on_temp": '''
def main() -> None:
    t = mk("m")
    n = t.tag()
    print("tag", n)
    t = mk("n")
    print(len(t.tag()))
''',
    "none_arg": '''
def g(a: D | None) -> None:
    print("g", a is None)


def main() -> None:
    g(None)
    g(mk("x"))
    print("end")
''',
    "unused_result": '''
def main() -> None:
    mk("a")
    print("after a")
    D("b", mk("c"))
    print("after b")
''',
    "field_read_temp": '''
class Box:
    __slots__ = ("d",)
    d: "D | None"

    def __init__(self, d: "D | None") -> None:
        self.d = d


def main() -> None:
    a = Box(mk("x"))
    n: D | None = a.d
    print("read", n is not None)
    if a.d is not None:
        print("has d")
    a.d = None
    print("cleared")
    n = None
    print("end")
''',
    "chain_order": '''
def main() -> None:
    a: D | None = D("1", D("2", D("3", D("4", None))))
    print("built")
    a = None
    print("dropped")
''',
    "chain_partial": '''
def main() -> None:
    c: D | None = D("3", D("4", None))
    a: D | None = D("1", D("2", c))
    print("built")
    a = None
    print("dropped a, c holds the tail")
    c = None
    print("end")
''',
    "two_fields_order": '''
class Pair:
    __slots__ = ("first", "second")
    first: D
    second: D

    def __init__(self, first: D, second: D) -> None:
        self.first = first
        self.second = second

    def __del__(self) -> None:
        f = self.first
        s = self.second
        print("del pair", f.name, s.name)


def main() -> None:
    p = Pair(mk("one"), mk("two"))
    print("built")
    p = Pair(mk("three"), mk("four"))
    print("rebuilt")
''',
    "holder_without_del": '''
class Holder:
    __slots__ = ("a", "b", "n")
    a: D
    b: D
    n: int

    def __init__(self, a: D, b: D, n: int) -> None:
        self.a = a
        self.b = b
        self.n = n


def main() -> None:
    h = Holder(mk("a"), mk("b"), 7)
    print("holder", h.n)
    h = Holder(mk("c"), mk("d"), 8)
    print("end")
''',
    "del_reads_next": '''
class N:
    __slots__ = ("v", "next")
    v: int
    next: "N | None"

    def __init__(self, v: int, next: "N | None") -> None:
        self.v = v
        self.next = next

    def __del__(self) -> None:
        nx = self.next
        if nx is not None:
            print("del", self.v, "next", nx.v)
        else:
            print("del", self.v, "last")


def main() -> None:
    n = N(1, N(2, N(3, None)))
    n = N(9, None)
    print("end")
''',
    "recursion_locals": '''
def rec(n: int) -> int:
    d = mk("r" + str(n))
    if n > 0:
        rec(n - 1)
    print("leaving", n)
    return n


def main() -> None:
    rec(3)
''',
    "method_chain_calls": '''
def pick(a: D, b: D, first: bool) -> D:
    if first:
        return a
    return b


def main() -> None:
    r = pick(mk("a"), mk("b"), True)
    print("picked", r.tag())
    r = pick(mk("c"), r, False)
    print("picked again", r.tag())
''',
    "while_walk": '''
def main() -> None:
    head: D | None = D("1", D("2", D("3", None)))
    cur: D | None = head
    while cur is not None:
        print("visit", cur.name)
        cur = cur.next
    print("walk done")
    head = None
    print("head dropped")
''',
    "counter_via_field": '''
class Log:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n


class T:
    __slots__ = ("id", "log")
    id: int
    log: Log

    def __init__(self, id: int, log: Log) -> None:
        self.id = id
        self.log = log

    def __del__(self) -> None:
        lg = self.log
        lg.n = lg.n * 10 + self.id
        print("del", self.id, lg.n)


def main() -> None:
    log = Log(0)
    a = T(1, log)
    b = T(2, log)
    a = T(3, log)
    print("end", log.n)
    log = Log(5)
''',
    "empty_class": '''
class E:
    def __del__(self) -> None:
        print("del E")


def main() -> None:
    e = E()
    print("made")
    e = E()
    print("end")
''',
    "del_name": '''
def main() -> None:
    a = mk("a")
    b = mk("b")
    print("built")
    del a
    print("deleted a")
    del b
    print("deleted b")
''',
    "del_alias": '''
def main() -> None:
    a = mk("a")
    b = a
    del a
    print("a gone, b holds", b.tag())
    del b
    print("end")
''',
    "del_param": '''
def f(p: D, q: D) -> None:
    x = mk("x")
    del p
    print("p deleted")


def main() -> None:
    f(mk("p"), mk("q"))
    print("end")
''',
    "del_then_exit": '''
def main() -> None:
    a = mk("a")
    b = mk("b")
    c = mk("c")
    del b
    print("end")
''',
    "chain_1m": '''
class N:
    __slots__ = ("v", "next")
    v: int
    next: "N | None"

    def __init__(self, v: int, next: "N | None") -> None:
        self.v = v
        self.next = next

    def __del__(self) -> None:
        if self.v % 100000 == 0:
            print("del", self.v)


def build(n: int) -> N | None:
    head: N | None = None
    for i in range(n):
        head = N(i, head)
    return head


def main() -> None:
    h: N | None = build(1000001)
    print("built")
    h = None
    print("dropped")
''',
    "tree_order": '''
class T:
    __slots__ = ("v", "l", "r")
    v: int
    l: "T | None"
    r: "T | None"

    def __init__(self, v: int, l: "T | None", r: "T | None") -> None:
        self.v = v
        self.l = l
        self.r = r

    def __del__(self) -> None:
        print("del", self.v)


def build(d: int, v: int) -> T | None:
    if d == 0:
        return None
    return T(v, build(d - 1, v * 2), build(d - 1, v * 2 + 1))


def main() -> None:
    t: T | None = build(4, 1)
    print("built")
    t = None
    print("dropped")
''',
    "del_drops_objects": '''
class W:
    __slots__ = ("n", "d")
    n: int
    d: D

    def __init__(self, n: int, d: D) -> None:
        self.n = n
        self.d = d

    def __del__(self) -> None:
        tmp = mk("tmp" + str(self.n))
        print("del W", self.n)


def main() -> None:
    w = W(1, mk("held"))
    w = W(2, mk("held2"))
    print("end")
''',
    "recursive_unwind": '''
def rec(n: int) -> int:
    d = mk("r" + str(n))
    if n == 0:
        raise ValueError("bottom")
    return rec(n - 1)


def main() -> None:
    try:
        rec(3)
    except ValueError:
        print("caught")
    print("after")
''',
    "loop_with_try": '''
def f(i: int) -> int:
    a = mk("f" + str(i))
    if i % 2 == 0:
        raise ValueError("even")
    return i


def main() -> None:
    last = mk("last0")
    for i in range(4):
        try:
            print(f(i))
        except ValueError as e:
            last = mk("last" + str(i + 1))
            print("even", i)
    print("end")
''',
    "method_owned_self": '''
class Acc:
    __slots__ = ("n", "d")
    n: int
    d: D

    def __init__(self, n: int, d: D) -> None:
        self.n = n
        self.d = d

    def bump(self, other: D) -> int:
        local = mk("local")
        return self.n + 1


def main() -> None:
    a = Acc(1, mk("held"))
    x = a.bump(mk("other"))
    print(x)
    a = Acc(5, mk("held2"))
    print("end")
''',
    "param_assigned": '''
def f(p: D, flag: bool) -> D:
    if flag:
        p = mk("new")
    return p


def main() -> None:
    a = f(mk("orig"), True)
    print("a", a.tag())
    b = f(mk("orig2"), False)
    print("b", b.tag())
''',
    "cond_expr_free": '''
def pick(n: int) -> D:
    if n > 0:
        return mk("pos")
    return mk("neg")


def main() -> None:
    x = pick(1)
    y = pick(0)
    print(x.tag(), y.tag())
    x = y
    print("rebound")
''',
}

REFUSE_SOURCES = {
    "del-call": '''
class D:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n

    def __del__(self) -> None:
        print("del", self.n)


def main() -> None:
    d = D(1)
    d.__del__()


if __name__ == "__main__":
    main()
''',
    "del-resurrect": '''
class Keep:
    __slots__ = ("o",)
    o: "R | None"

    def __init__(self, o: "R | None") -> None:
        self.o = o


class R:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n

    def __del__(self) -> None:
        k = Keep(self)
        print("del", self.n)


def main() -> None:
    r = R(1)


if __name__ == "__main__":
    main()
''',
    "del-resurrect-return": '''
class R:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n

    def __del__(self) -> None:
        x = ident(self)


def ident(r: R) -> R:
    return r


def main() -> None:
    r = R(1)


if __name__ == "__main__":
    main()
''',
    "del-field-order": '''
class F:
    __slots__ = ("a", "b")
    a: int
    b: int

    def __init__(self, a: int, b: int) -> None:
        self.b = b
        if a > 0:
            self.a = a
        else:
            self.a = 0

    def __del__(self) -> None:
        print("del")


def main() -> None:
    f = F(1, 2)


if __name__ == "__main__":
    main()
''',
    "del-global": '''
class D:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n

    def __del__(self) -> None:
        print("del", self.n)


g = D(5)


def main() -> None:
    print("x")


if __name__ == "__main__":
    main()
''',
    "del-global-main": '''
class D:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n

    def __del__(self) -> None:
        print("del", self.n)


def main() -> None:
    print("x")


if __name__ == "__main__":
    d = D(1)
    main()
''',
    "del-exit": '''
import sys


class X:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n

    def __del__(self) -> None:
        sys.exit(3)


def main() -> None:
    x = X(1)


if __name__ == "__main__":
    main()
''',
    "del-cycle-reach": '''
class C:
    __slots__ = ("other", "d")
    other: "C | None"
    d: "D | None"

    def __init__(self, other: "C | None", d: "D | None") -> None:
        self.other = other
        self.d = d


class D:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n

    def __del__(self) -> None:
        print("del")


def main() -> None:
    a = C(None, D(1))
    b = C(a, None)
    a.other = b


if __name__ == "__main__":
    main()
''',
    "del-container": '''
class D:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n

    def __del__(self) -> None:
        print("del", self.n)


def main() -> None:
    xs = [D(1), D(2)]
    print(len(xs))


if __name__ == "__main__":
    main()
''',
    "del-inherit": '''
class B:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n

    def __del__(self) -> None:
        print("del B")


class S(B):
    __slots__ = ()


def main() -> None:
    s = S(1)


if __name__ == "__main__":
    main()
''',
    "del-param-signature": '''
class B:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n

    def __del__(self, x: int = 0) -> None:
        print("del B")


def main() -> None:
    s = B(1)


if __name__ == "__main__":
    main()
''',
}

REFUSE_SOURCES.update({
    "cycle-del": '''
class D:
    __slots__ = ("n", "other")
    n: int
    other: "D | None"

    def __init__(self, n: int, other: "D | None") -> None:
        self.n = n
        self.other = other

    def __del__(self) -> None:
        print("del", self.n)


def main() -> None:
    a = D(1, None)
    b = D(2, a)
    a.other = b


if __name__ == "__main__":
    main()
''',
    "del-read-after": '''
class D:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n

    def __del__(self) -> None:
        print("del", self.n)


def main() -> None:
    x = D(1)
    del x
    print(x.n)


if __name__ == "__main__":
    main()
''',
    "del-in-loop": '''
class D:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n

    def __del__(self) -> None:
        print("del", self.n)


def main() -> None:
    for i in range(2):
        x = D(i)
        del x


if __name__ == "__main__":
    main()
''',
    "del-exc-class": '''
class E(Exception):
    def __del__(self) -> None:
        print("del")


def main() -> None:
    raise E()


if __name__ == "__main__":
    main()
''',
    "del-exc-escape": '''
class D:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n

    def __del__(self) -> None:
        print("del", self.n)


def main() -> None:
    saved = None
    try:
        raise ValueError("x")
    except ValueError as e:
        saved = e


if __name__ == "__main__":
    main()
''',
})


@pytest.mark.parametrize("name", list(BODIES_NORMAL))
def test_corpus_matches_cpython(tmp_path: Path, name: str):
    """Rules 1 to 5 of the design: binding, `del`, function exit in reverse slot order with the parameters last, owned
    arguments, temporaries, one object's release (`__del__` first, then the fields in `__init__` order), cascades."""
    nat, py, stats = run_both(tmp_path, source(BODIES_NORMAL[name]), name, defines=("TPA_DEL_STATS",))
    assert_same(nat, py, name)
    assert balanced(stats), (name, stats)               # every object built had its `__del__` run exactly once


def test_chain_of_a_million_runs_in_constant_c_stack(tmp_path: Path):
    """No trash-limit deferral for a class in DelSet: the explicit work stack replays the nested order whatever the depth.
    The binary runs with a 256 KB C stack (a recursive release would overflow it), and ASan stays quiet under TP_SANITIZE."""
    _need_cc()
    src = _write(tmp_path, source(BODIES_NORMAL["chain_1m"]), "chain.py")
    exe = aot.build(src, tmp_path / "chain_bin")

    def small_stack() -> None:
        import resource                               # (POSIX only)
        resource.setrlimit(resource.RLIMIT_STACK, (256 * 1024, resource.getrlimit(resource.RLIMIT_STACK)[1]))

    if os.environ.get("TP_SANITIZE") == "1" or sys.platform == "win32":
        small_stack = None                            # (ASan needs its own stack room; Windows has no rlimit and no
                                                      # preexec_fn, and its main thread keeps the 1 MB default stack)
    nat = subprocess.run([str(exe)], capture_output=True, env=_env(), preexec_fn=small_stack, timeout=120)
    py = subprocess.run([sys.executable, str(src)], capture_output=True, timeout=120)
    assert_same(nat, py, "chain_1m")


def test_branching_tree_order_is_the_nested_order(tmp_path: Path):
    nat, py, _ = run_both(tmp_path, source(BODIES_NORMAL["tree_order"]), "tree")
    assert_same(nat, py, "tree")
    assert nat.stdout.count(b"del ") == 15


def test_default_deferral_mutant_changes_the_tree_order(tmp_path: Path):
    """Mutant: parking a child past depth 2 (what a trash limit does) changes the order in a branching tree."""
    nat, py, _ = run_both(tmp_path, source(BODIES_NORMAL["tree_order"]), "tree_m", defines=("TPA_DEL_DEFER=2",))
    assert nat.stdout != py.stdout


# --- refusals -------------------------------------------------------------------------------------------------------

REFUSE_EXPECTED = {
    "del-call": "aot/del-call", "del-resurrect": "aot/del-resurrect", "del-resurrect-return": "aot/del-resurrect",
    "del-field-order": "aot/del-field-order", "del-global": "aot/del-global", "del-global-main": "aot/del-global",
    "del-exit": "aot/del-exit", "del-cycle-reach": "aot/del-cycle-reach",   # (a list of D: accepted since D1c)
    "del-inherit": "aot/del-inherit", "del-param-signature": "aot/parameters", "cycle-del": "aot/cycle-del",
    "del-read-after": "aot/del-statement", "del-in-loop": "aot/del-statement", "del-exc-class": "aot/exc-override",
    "del-exc-escape": "aot/exc-use",
}


@pytest.mark.parametrize("name", list(REFUSE_EXPECTED))
def test_refusals_name_the_rule_and_the_line(tmp_path: Path, name: str):
    src = _write(tmp_path, REFUSE_SOURCES[name], "refused.py")
    with pytest.raises(aot.AotError) as err:
        aot.generate(src)
    rules = {f.rule for f in err.value.findings}
    assert REFUSE_EXPECTED[name] in rules, (name, rules)
    hit = next(f for f in err.value.findings if f.rule == REFUSE_EXPECTED[name])
    assert hit.line >= 1 and hit.path.endswith("refused.py")


def test_library_build_accepts_a_class_with_a_finalizer(tmp_path: Path):
    """D1a refused it (`aot/del-library`); PR-D1d builds it (`test_aot_tier_d1d.py` runs such libraries)."""
    mod = _write(tmp_path, PRE + "\n\ndef run(n: int) -> int:\n    d = mk(str(n))\n    return len(d.name)\n", "lib1.py")
    c_text, _, _ = aot.generate_library(mod, exports=["run"], prefix="l1")
    assert "tpa_lib_drop_keep();" in c_text and "aot/del-library" not in c_text


# --- allocation, counts, slot order -----------------------------------------------------------------------------------

def test_classes_in_delset_are_heap_counted_never_virtual_or_region(tmp_path: Path):
    src = _write(tmp_path, source('''
class Holder:
    __slots__ = ("a", "n")
    a: D
    n: int

    def __init__(self, a: D, n: int) -> None:
        self.a = a
        self.n = n


def main() -> None:
    h = Holder(mk("a"), 1)
    d = mk("b")
    print(h.n, d.tag())
'''), "alloc.py")
    report = aot.explain_alloc(src)
    assert "-> virtual" not in report and "-> region" not in report, report
    assert report.count("-> heap-rc") >= 2, report


def test_field_elision_is_off_for_delset_classes():
    ca = classes_mod.ClassAnalysis(immutable_fields=frozenset({("D", "next")}), del_set=frozenset({"D"}))
    assert not ca.field_elidable("D", "next")
    other = classes_mod.ClassAnalysis(immutable_fields=frozenset({("E", "x")}))
    assert other.field_elidable("E", "x")


def test_slot_order_is_the_one_of_cpython_itself():
    import ast
    fn = ast.parse("def f(p, q):\n    x = 1\n    for y in q:\n        z = y\n    w = x\n").body[0]
    assert delplan.slot_order(fn) == ["p", "q", "x", "y", "z", "w"]
    assert delplan.host_minor() == f"{sys.version_info.major}.{sys.version_info.minor}"


def test_programs_without_a_finalizer_generate_the_c_they_did_before():
    """An empty DelSet changes nothing: the generated C of the benchmarks hashes to what it did before PR-D1a (recorded
    from the emitter at the parent commit; refresh the table only with a deliberate emitter change). Refreshed for
    binary_trees_region, fannkuch, nbody, spectral_norm and wordfreq when narrow versions were added (#443,
    aot/narrow.py): each has a function with a big-integer parameter, which now has a second version. Refreshed for
    binary_trees (a temporary instance is released after its statement) and for fannkuch and wordfreq (`%` by an int64
    divisor is an int64) with #443, test_aot_statement_temporaries.py and test_aot_mod_int64.py. Refreshed for
    binary_trees_region when a loop of `main` could become a function of its own (#443, aot/outline.py)."""
    golden = {
        "binary_trees.py": "6473eeec1b46bf3c", "binary_trees_region.py": "7cd2d482fc56a203", "empty.py": "ee9d06054211aded",
        "fannkuch.py": "86dcecbbd70c5b77", "hello.py": "bd35074c36beb90d", "nbody.py": "e229ede6ef314095",
        "spectral_norm.py": "e4ead7bb929a6e85", "wordfreq.py": "20637a2f0e3e10d2",
    }
    for name, want in golden.items():
        c = aot.generate(REPO / "benchmarks" / "typedpython" / "py" / name)
        assert hashlib.sha256(c.encode()).hexdigest()[:16] == want, name
        assert "tpa_del" not in c and "tpa_keep" not in c, name


# --- mutants: one release rule broken at a time, the corpus must notice -----------------------------------------------

def detects(tmp_path: Path, names: list[str], bodies: dict[str, str]) -> bool:
    """True if some program of `names` no longer matches CPython (or is refused, or crashes) with the mutant applied."""
    for name in names:
        try:
            nat, py, stats = run_both(tmp_path, source(bodies[name]), f"m_{name}", defines=("TPA_DEL_STATS",))
        except aot.AotError:
            return True
        except Exception:      # noqa: BLE001 - a crash of the build counts as noticed
            return True
        if not same(nat, py) or not balanced(stats):
            return True
    return False


def test_mutant_forward_local_order(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(emit_mod._Fn, "del_releases", _forward_releases)
    assert detects(tmp_path, ["exit_order", "exit_order_late_local", "loop_variable"], BODIES_NORMAL)


def _forward_releases(self):
    names = self.del_names()
    order = self.g.del_slots(self.f)
    if not names or order is None:
        return []
    names.sort(key=lambda x: order.index(x[0]))
    return [f"    tpa_cls_{emit_mod.mangle(c)}_release(v_{emit_mod.mangle(n)});" for n, c in names]


def test_mutant_statement_end_temporaries(tmp_path: Path, monkeypatch):
    """An argument temporary kept until the statement ends (and passed borrowed-and-retained) is released after `print`."""
    def take(self, slot):
        if slot == "NULL":
            return "NULL"
        cls = next(c for c, n in self.obj_slots if n == slot)
        t = self.tmp(self.g.cls_ptr(cls), "NULL")
        self.emit(f"{t} = {slot}; tpa_cls_{emit_mod.mangle(cls)}_retain({t});")
        return t
    monkeypatch.setattr(emit_mod._Fn, "take", take)
    assert detects(tmp_path, ["arg_in_print", "arg_temp_order", "arg_rebind_frees_temp"], BODIES_NORMAL)


def test_mutant_borrowed_field_elision(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(classes_mod.ClassAnalysis, "field_elidable",
                        lambda self, cls, f: cls not in self.cyclic_classes and (cls, f) in self.immutable_fields)
    assert detects(tmp_path, ["two_fields_order", "del_reads_next"], BODIES_NORMAL)
