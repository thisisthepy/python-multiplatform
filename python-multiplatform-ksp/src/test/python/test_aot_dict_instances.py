"""TypedPython AOT (#443): class instances as dict values, `dict[K, C]`.

Covers (design: docs/design/typedpython-aot.md 4.3.2, "Instances as dict values"):
  - every operation the design lists, on a dict of an acyclic class: the program prints what CPython prints;
  - a dict of a cyclic-capable class is a tracked object: a ring whose only owner is a dict, and the cycle
    `Cache -> dict[int, Node] -> Node -> Cache` through a dict FIELD, are collected (`-DTPA_GC_STATS`: nothing
    remains at exit, with the default trigger and with `-DTPA_GC_STRESS`);
  - values compare by identity (`==` of two dicts, `in d.values()`, `in d.items()`), as CPython does for a class with
    no `__eq__`; `popitem`;
  - the refusals, each with its reason;
  - `xs[i] = C(...)` and `d[k] = C(...)`: the hidden temporary of the constructor call knows its class (the list form
    failed with an internal `_tp0 has the type obj` before this change);
  - a dict field, method parameters and returns;
  - a dict of instances of an acyclic class shared with threads; of a cyclic-capable class it is `aot/thread-cycle`;
  - a library: `dict[K, C]` is refused at the boundary (`aot/export`) and compiles inside.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from typedpython import aot
from typedpython.aot import cc as cc_mod

ROOT = Path(__file__).resolve().parents[4]
LRU = ROOT / "benchmarks" / "typedpython" / "py" / "lru_cache.py"
STATS = re.compile(r"^tpa_gc: collections=(\d+) freed=(\d+) exit_freed=(\d+) remaining=(\d+)$", re.M)


def _write(tmp_path: Path, src: str, name: str = "prog.py") -> Path:
    p = tmp_path / name
    p.write_text(textwrap.dedent(src).lstrip(), encoding="utf-8")
    return p


def _run_aot(exe: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if cc_mod.sanitizing() and sys.platform.startswith("linux"):
        env["ASAN_OPTIONS"] = env.get("ASAN_OPTIONS", "") + ":detect_leaks=1"
    return subprocess.run([str(exe), *args], capture_output=True, text=True, env=env)


def _same(tmp_path: Path, src: str, args: list[str] | None = None, name: str = "prog.py", allow: tuple[str, ...] = ()) -> str:
    """The program built without CPython prints what CPython prints; returns that text."""
    p = _write(tmp_path, src, name)
    exe = aot.build(p, tmp_path / (p.stem + "_bin"), allow_collector=allow)
    cp = subprocess.run([sys.executable, str(p), *(args or [])], capture_output=True, text=True)
    r = _run_aot(exe, args or [])
    assert cp.returncode == 0, cp.stderr
    assert (r.returncode, r.stdout, r.stderr) == (0, cp.stdout, ""), r.stderr
    return r.stdout


def _stats(tmp_path: Path, p: Path, args: list[str], *, stress: bool) -> tuple[str, tuple[int, int, int, int]]:
    defines = ("TPA_GC_STATS",) + (("TPA_GC_STRESS",) if stress else ())
    exe = aot.build(p, tmp_path / (p.stem + ("_stress" if stress else "_stats")), defines=defines)
    r = _run_aot(exe, args)
    assert r.returncode == 0, r.stderr
    m = STATS.search(r.stderr)
    assert m is not None, r.stderr
    return r.stdout, tuple(int(x) for x in m.groups())      # type: ignore[return-value]


def _messages(tmp_path: Path, source: str) -> str:
    with pytest.raises(aot.AotError) as raised:
        aot.generate(_write(tmp_path, source))
    return "\n".join(f"{f.rule}: {f.message}" for f in raised.value.findings)


LEAF = 'class Leaf:\n    __slots__ = ("name", "count")\n    name: str\n    count: int\n\n    def __init__(self, name: str, count: int) -> None:\n        self.name = name\n        self.count = count\n\n'

OPERATIONS = 'class Leaf:\n    __slots__ = ("name", "count")\n    name: str\n    count: int\n\n    def __init__(self, name: str, count: int) -> None:\n        self.name = name\n        self.count = count\n\n    def bump(self, by: int) -> int:\n        self.count = self.count + by\n        return self.count\n\n\ndef show(d: dict[str, Leaf]) -> None:\n    for k, v in d.items():\n        print(k, v.name, v.count)\n    print(len(d))\n\n\ndef make(n: int) -> dict[int, Leaf]:\n    out: dict[int, Leaf] = {}\n    for i in range(n):\n        out[i * 3] = Leaf("n" + str(i), i)\n    return out\n\n\ndef main() -> None:\n    d: dict[str, Leaf] = {}\n    a: Leaf = Leaf("a", 1)\n    d["a"] = a\n    d["b"] = Leaf("b", 2)\n    x: Leaf = d["a"]\n    x.count = x.count + 10\n    print(a.count, x.count, x is a)\n    x = d["b"]\n    print(x.bump(5), x.name)\n    show(d)\n    d["a"] = Leaf("a2", 100)\n    x = d["a"]\n    print(a.count, x.count)\n    g: Leaf | None = d.get("zz")\n    if g is None:\n        print("absent")\n    g = d.get("b")\n    if g is not None:\n        print("got", g.name, g.count)\n    dflt: Leaf = Leaf("dflt", -1)\n    x = d.get("q", dflt)\n    y: Leaf = d.get("a", dflt)\n    print(x.name, y.name)\n    x = d.setdefault("c", dflt)\n    y = d.setdefault("a", dflt)\n    print(x.name, y.name, len(d))\n    p: Leaf = d.pop("c")\n    print(p is dflt, len(d), "c" in d, "a" in d, "c" not in d)\n    x = d.pop("nope", dflt)\n    print(x.name)\n    try:\n        d.pop("nope")\n    except KeyError as e1:\n        print("KeyError", e1)\n    try:\n        x = d["missing"]\n        print(x.name)\n    except KeyError as e2:\n        print("KeyError", e2)\n    del d["b"]\n    try:\n        del d["b"]\n    except KeyError as e3:\n        print("KeyError", e3)\n    show(d)\n    for k in d:\n        print(k)\n    for v in d.values():\n        v.count = v.count + 1\n        print(v.name, v.count)\n    c: dict[str, Leaf] = d.copy()\n    c["new"] = Leaf("new", 7)\n    x = c["a"]\n    y = d["a"]\n    print(len(c), len(d), x is y)\n    e: dict[str, Leaf] = dict(d)\n    e.update(c)\n    show(e)\n    e.clear()\n    print(len(e), bool(e), bool(c))\n    m: dict[int, Leaf] = make(40)\n    t: int = 0\n    for i, leaf in m.items():\n        t += i * leaf.count\n    x = m[39 * 3]\n    print(t, len(m), x.name)\n    for i in range(0, 120, 6):\n        del m[i]\n    x = m[3]\n    print(len(m), x.name, 6 in m, 9 in m)\n    try:\n        for k2 in m:\n            del m[k2]\n    except RuntimeError as err:\n        print("RuntimeError", err)\n    lit: dict[str, Leaf] = {"x": Leaf("x", 1), "y": a, "x2": a}\n    x = lit["y"]\n    y = lit["x2"]\n    z: Leaf = lit["x"]\n    print(len(lit), x is y, z.count)\n    tk: dict[tuple[int, str], Leaf] = {}\n    tk[(1, "a")] = a\n    x = tk[(1, "a")]\n    print(x.name, (2, "b") in tk)\n    bk: dict[bool, Leaf] = {True: a}\n    x = bk[True]\n    print(x.name, len(bk))\n\n\nif __name__ == "__main__":\n    main()\n'

CYCLES = 'import sys\n\n\nclass Node:\n    __slots__ = ("key", "value", "prev", "next", "owner")\n    key: int\n    value: int\n    prev: "Node | None"\n    next: "Node | None"\n    owner: "Cache | None"\n\n    def __init__(self, key: int, value: int) -> None:\n        self.key = key\n        self.value = value\n        self.prev = None\n        self.next = None\n        self.owner = None\n\n\nclass Cache:\n    __slots__ = ("table", "size")\n    table: dict[int, Node]\n    size: int\n\n    def __init__(self, size: int) -> None:\n        self.table = {}\n        self.size = size\n\n    def put(self, key: int, value: int) -> None:\n        n: Node = Node(key, value)\n        n.owner = self\n        self.table[key] = n\n\n    def total(self) -> int:\n        t: int = 0\n        for v in self.table.values():\n            t += v.value\n        return t\n\n\ndef ring(n: int) -> dict[int, Node]:\n    d: dict[int, Node] = {}\n    first: Node = Node(0, 0)\n    d[0] = first\n    last: Node = first\n    for i in range(1, n):\n        cur: Node = Node(i, i * i)\n        cur.prev = last\n        last.next = cur\n        d[i] = cur\n        last = cur\n    last.next = first\n    first.prev = last\n    return d\n\n\ndef churn(rounds: int) -> int:\n    acc: int = 0\n    for r in range(rounds):\n        c: Cache = Cache(8)\n        for k in range(8):\n            c.put(k, r + k)\n        acc += c.total()\n        d: dict[int, Node] = ring(5)\n        x: Node = d[4]\n        nx: Node | None = x.next\n        if nx is not None:\n            acc += nx.key + len(d)\n        e: dict[int, Node] = d.copy()\n        del d[0]\n        acc += len(e) - len(d)\n    return acc\n\n\ndef main() -> None:\n    n: int = int(sys.argv[1])\n    print(churn(n))\n    keep: Cache = Cache(3)\n    keep.put(1, 10)\n    keep.put(2, 20)\n    print(churn(n), keep.total(), len(keep.table))\n    t: dict[int, Node] = keep.table\n    y: Node = t[2]\n    o: Cache | None = y.owner\n    if o is not None:\n        print(o is keep, o.size)\n\n\nif __name__ == "__main__":\n    main()\n'

IDENTITY = 'class Leaf:\n    __slots__ = ("name", "count")\n    name: str\n    count: int\n\n    def __init__(self, name: str, count: int) -> None:\n        self.name = name\n        self.count = count\n\ndef main() -> None:\n    d: dict[str, Leaf] = {"a": Leaf("a", 1)}\n    e: dict[str, Leaf] = d.copy()\n    print(d == e, d != e)\n    x: Leaf = d["a"]\n    print(x in d.values(), ("a", x) in d.items())\n    e["b"] = Leaf("a", 1)\n    f: dict[str, Leaf] = {"a": Leaf("a", 1)}\n    print(d == e, d == f, d != f, x in f.values(), ("a", x) in f.items(), d.items() == e.items())\n    print(d.keys())\n\n\nif __name__ == "__main__":\n    main()\n'

POPITEM = 'class Leaf:\n    __slots__ = ("name", "count")\n    name: str\n    count: int\n\n    def __init__(self, name: str, count: int) -> None:\n        self.name = name\n        self.count = count\n\ndef main() -> None:\n    d: dict[str, Leaf] = {}\n    d["q"] = Leaf("q", 4)\n    d["r"] = Leaf("r", 5)\n    k, v = d.popitem()\n    print(k, v.name, len(d))\n    d.popitem()\n    print(len(d))\n    try:\n        d.popitem()\n    except KeyError as err:\n        print(err)\n\n\nif __name__ == "__main__":\n    main()\n'

LIST_STORE = 'class Leaf:\n    __slots__ = ("name", "count")\n    name: str\n    count: int\n\n    def __init__(self, name: str, count: int) -> None:\n        self.name = name\n        self.count = count\n\n\ndef main() -> None:\n    xs: list[Leaf] = [Leaf("a", 1), Leaf("b", 2)]\n    xs[0] = Leaf("c", 3)\n    for x in xs:\n        print(x.name, x.count)\n\n\nif __name__ == "__main__":\n    main()\n'

THREAD = 'class Leaf:\n    __slots__ = ("name", "count")\n    name: str\n    count: int\n\n    def __init__(self, name: str, count: int) -> None:\n        self.name = name\n        self.count = count\n\nimport threading\n\n\ndef work(d: dict[str, Leaf]) -> None:\n    d["t"] = Leaf("t", 9)\n\n\ndef main() -> None:\n    d: dict[str, Leaf] = {}\n    t = threading.Thread(target=work, args=(d,))\n    t.start()\n    t.join()\n    print(len(d))\n\n\nif __name__ == "__main__":\n    main()\n'

THREAD_CYCLE = 'import threading\n\n\nclass Node:\n    __slots__ = ("key", "next")\n    key: int\n    next: "Node | None"\n\n    def __init__(self, key: int) -> None:\n        self.key = key\n        self.next = None\n\n\ndef work(d: dict[int, Node]) -> None:\n    n: Node = Node(1)\n    n.next = n\n    d[1] = n\n\n\ndef main() -> None:\n    d: dict[int, Node] = {}\n    t = threading.Thread(target=work, args=(d,))\n    t.start()\n    t.join()\n    print(len(d))\n\n\nif __name__ == "__main__":\n    main()\n'

FIELDS = 'import sys\n\n\nclass Leaf:\n    __slots__ = ("name", "count")\n    name: str\n    count: int\n\n    def __init__(self, name: str, count: int) -> None:\n        self.name = name\n        self.count = count\n\n\nclass Registry:\n    __slots__ = ("table", "hits")\n    table: dict[str, Leaf]\n    hits: int\n\n    def __init__(self, table: dict[str, Leaf]) -> None:\n        self.table = table\n        self.hits = 0\n\n    def find(self, name: str) -> "Leaf | None":\n        got: Leaf | None = self.table.get(name)\n        if got is not None:\n            self.hits = self.hits + 1\n        return got\n\n    def add(self, leaf: Leaf) -> None:\n        self.table[leaf.name] = leaf\n\n    def all(self) -> dict[str, Leaf]:\n        return self.table\n\n    def swap(self, other: dict[str, Leaf]) -> dict[str, Leaf]:\n        old: dict[str, Leaf] = self.table\n        self.table = other\n        return old\n\n\ndef count_of(leaf: "Leaf | None") -> int:\n    if leaf is None:\n        return -1\n    return leaf.count\n\n\ndef build(n: int) -> dict[str, Leaf]:\n    d: dict[str, Leaf] = {}\n    for i in range(n):\n        d["k" + str(i)] = Leaf("k" + str(i), i)\n    return d\n\n\ndef main() -> None:\n    n: int = int(sys.argv[1])\n    reg: Registry = Registry(build(n))\n    reg.add(Leaf("extra", 99))\n    print(count_of(reg.find("k1")), count_of(reg.find("nope")), count_of(reg.table.get("extra")), reg.hits)\n    if reg.table.get("zz") is None:\n        print("none")\n    if reg.table.get("k0") is not None:\n        print("some")\n    t: dict[str, Leaf] = reg.all()\n    print(len(t), len(reg.table))\n    old: dict[str, Leaf] = reg.swap({})\n    print(len(old), len(reg.table))\n    reg.add(Leaf("z", 1))\n    total: int = 0\n    for k, v in old.items():\n        total += v.count + len(k)\n    for v2 in reg.table.values():\n        total += v2.count\n    print(total)\n    while len(old) > 2:\n        k3, v3 = old.popitem()\n        total += v3.count\n    print(total, len(old))\n    old.clear()\n    print(len(old))\n\n\nif __name__ == "__main__":\n    main()\n'

THREADS = 'import sys\nimport threading\n\n\nclass Leaf:\n    __slots__ = ("name", "count")\n    name: str\n    count: int\n\n    def __init__(self, name: str, count: int) -> None:\n        self.name = name\n        self.count = count\n\n\ndef work(d: dict[int, Leaf], base: int, n: int, seen: list[int]) -> None:\n    hit: int = 0\n    for i in range(n):\n        d[base + i] = Leaf("w", base + i)\n        got: Leaf | None = d.get(i)\n        if got is not None:\n            hit += 1\n        if i % 7 == 0:\n            d.pop(base + i)\n    snap: dict[int, Leaf] = d.copy()\n    for v in snap.values():\n        hit += v.count % 2\n    seen.append(hit)\n\n\ndef main() -> None:\n    n: int = int(sys.argv[1])\n    d: dict[int, Leaf] = {}\n    seen: list[int] = []\n    ts: list[threading.Thread] = []\n    for k in range(4):\n        ts.append(threading.Thread(target=work, args=(d, k * n, n, seen)))\n    for t in ts:\n        t.start()\n    for t in ts:\n        t.join()\n    total: int = 0\n    for key, leaf in d.items():\n        total += leaf.count - key\n    print(len(d), total, len(seen))\n\n\nif __name__ == "__main__":\n    main()\n'

LIBRARY = 'class Leaf:\n    __slots__ = ("name", "count")\n    name: str\n    count: int\n\n    def __init__(self, name: str, count: int) -> None:\n        self.name = name\n        self.count = count\n\n\ndef total(d: dict[int, Leaf]) -> int:\n    t: int = 0\n    for v in d.values():\n        t += v.count\n    return t\n\n\ndef inner(n: int) -> int:\n    d: dict[int, Leaf] = {}\n    for i in range(n):\n        d[i] = Leaf("x", i)\n    return total(d)\n'


def test_every_operation_prints_what_cpython_prints(tmp_path: Path):
    out = _same(tmp_path, OPERATIONS)
    assert "KeyError 'missing'" in out and "RuntimeError dictionary changed size during iteration" in out


def test_the_lru_cache_benchmark_builds_and_prints_what_cpython_prints(tmp_path: Path):
    """The second object-heavy benchmark of decision D9: a dict[int, Node] and a doubly linked list of Node."""
    assert _same(tmp_path, LRU.read_text(encoding="utf-8"), ["20000"], name="lru_cache.py", allow=("lru_cache",)).count(" ") == 4


@pytest.mark.collector
@pytest.mark.parametrize("stress", [False, True])
def test_cycles_through_a_dict_are_collected(tmp_path: Path, stress: bool):
    """A ring of Node owned only by a dict, and `Cache -> dict -> Node -> Cache` through the dict field `table`:
    nothing tracked remains at exit."""
    p = _write(tmp_path, CYCLES)
    cp = subprocess.run([sys.executable, str(p), "60"], capture_output=True, text=True)
    out, (_collections, freed, exit_freed, remaining) = _stats(tmp_path, p, ["60"], stress=stress)
    assert out == cp.stdout
    assert remaining == 0 and freed + exit_freed > 60 * 15        # (per round: a Cache, its dict, 8 nodes, a ring of 5)
    if stress:
        assert freed > exit_freed                                  # collected while the program ran, not only at exit


@pytest.mark.collector
def test_a_dict_of_a_cyclic_capable_class_is_tracked_and_of_an_acyclic_one_is_not(tmp_path: Path):
    c = aot.generate(_write(tmp_path, CYCLES))
    assert "tpa_dict_new_obj_gc(" in c and "TPA_GC_DICT_OF(p->f_table)" in c
    c = aot.generate(_write(tmp_path, OPERATIONS, "ops.py"))
    assert "tpa_dict_new_obj(" in c and "tpa_dict_new_obj_gc(" not in c and "tp_aot_gc.h" not in c


def test_values_compare_by_identity(tmp_path: Path):
    # two dicts holding the same instance are equal; an equal-looking other instance is another value
    assert _same(tmp_path, IDENTITY).splitlines() == ["True False", "True True", "False False True False False False",
                                                     "dict_keys(['a'])"]     # (the keys view still prints)


def test_fields_method_parameters_and_returns(tmp_path: Path):
    """A dict of instances as a class field, passed to and returned from methods, `get` used as an argument and
    against None."""
    _same(tmp_path, FIELDS, ["30"])


def test_four_threads_store_read_pop_and_copy_one_dict(tmp_path: Path):
    _same(tmp_path, THREADS, ["300"])


def test_popitem(tmp_path: Path):
    _same(tmp_path, POPITEM)


def test_a_constructor_call_stored_into_a_list_item(tmp_path: Path):
    assert _same(tmp_path, LIST_STORE) == "c 3\nb 2\n"


@pytest.mark.parametrize("body, reason", [
    ('d: dict[str, Leaf] = {"a": Leaf("a", 1)}\n    print(d)', "(aot/repr)"),
    ('d: dict[str, Leaf] = {"a": Leaf("a", 1)}\n    print(f"{d}")', "(aot/repr)"),
    ('d: dict[str, Leaf] = {"a": Leaf("a", 1)}\n    print(d.values())', "(aot/repr)"),
    ('d: dict[str, Leaf] = {"a": Leaf("a", 1)}\n    print(d.items())', "(aot/repr)"),
    ('d: dict[str, Leaf] = {"a": Leaf("a", 1)}\n    print(len(d.items() & d.items()))',
     "are not a set of tuples"),
    ('d: dict[str, Leaf | None] = {}\n    print(len(d))', "outside the AOT mode"),
    ('d: dict[str, dict[int, Leaf]] = {}\n    print(len(d))', "outside the AOT mode"),
    ('d: list[dict[int, Leaf]] = []\n    print(len(d))', "outside the AOT mode"),
    ('d: dict[str, Leaf] = {}\n    d["a"] = None\n    print(len(d))', "is not known to be a `Leaf` instance"),
])
def test_refusals(tmp_path: Path, body: str, reason: str):
    src = LEAF + "def main() -> None:\n    " + body + '\n\n\nif __name__ == "__main__":\n    main()\n'
    assert reason in _messages(tmp_path, src)


def test_a_maybe_none_value_is_refused(tmp_path: Path):
    src = LEAF + textwrap.dedent("""
        def put(d: dict[str, Leaf], x: "Leaf | None") -> None:
            d["x"] = x


        def main() -> None:
            d: dict[str, Leaf] = {}
            put(d, None)
            print(len(d))


        if __name__ == "__main__":
            main()
    """)
    assert "may be None" in _messages(tmp_path, src)


def test_a_class_with_eq_is_not_compared_through_a_dict(tmp_path: Path):
    src = IDENTITY.replace("        self.count = count\n", "        self.count = count\n\n"
                           '    def __eq__(self, other: "Leaf") -> bool:\n        return self.count == other.count\n', 1)
    assert "(aot/eq)" in _messages(tmp_path, src)


def test_a_class_with_a_finalizer_is_not_a_dict_value(tmp_path: Path):
    src = LEAF.replace("        self.count = count\n", "        self.count = count\n\n"
                       "    def __del__(self) -> None:\n        print(\"del\", self.name)\n", 1)
    src += ('def main() -> None:\n    d: dict[str, Leaf] = {}\n    d["a"] = Leaf("a", 1)\n    print(len(d))\n\n\n'
            'if __name__ == "__main__":\n    main()\n')
    assert "aot/del-container-op" in _messages(tmp_path, src)


def test_a_dict_of_instances_shared_with_a_thread(tmp_path: Path):
    assert _same(tmp_path, THREAD) == "1\n"
    assert "aot/thread-cycle" in _messages(tmp_path, THREAD_CYCLE)


def test_a_library_refuses_the_dict_at_its_boundary_and_compiles_it_inside(tmp_path: Path):
    src = _write(tmp_path, LIBRARY, "lib.py")
    with pytest.raises(aot.AotError) as e:
        aot.generate_library(src, exports=["total"], prefix="lp")
    assert [f.rule for f in e.value.findings] == ["aot/export"], [aot.format_finding(f) for f in e.value.findings]
    c_text, _header, _description = aot.generate_library(src, exports=["inner"], prefix="lp")
    assert "tpa_dict_new_obj(" in c_text
