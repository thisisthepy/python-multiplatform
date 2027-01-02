"""TypedPython AOT (#443): a `list[int]`, `list[float]` or `list[bool]` field used through the field.

Before this change such a field could only be bound to a name (`ns = o.nums`) or bound from one: `o.nums[i]`,
`len(o.nums)`, `o.nums.append(v)`, `for x in o.nums`, `print(o.nums)` and `self.nums = []` were refused (the last two
with an internal `verify/array-escape`). Design: docs/design/typedpython-aot.md 4.3.2, "A list of numbers held by a
field".

Covers:
  - every use a list NAME has, through the field: subscripts (read, store, `op=`, slices), `len`, `sum`, `min`,
    `max`, `in`, the methods, loops, `print`, `sorted`, concatenation operands, through `self`, a name and a chain;
  - a list made in place as the field's value (`self.nums = []`, `[a, b]`, `[0.5] * 2`);
  - the field's list is shared, not copied: a name bound to it sees a later append, and a field rebound inside a
    method leaves the old list with its holder;
  - CPython's order: the stored value before the object and the index, an IndexError after the value's print;
  - the refusal: a statement that calls a program function before the field would read the field too early, and is
    refused with the reason (the program prints a different list in CPython when the call rebinds the field);
  - a cyclic pair holding such lists is collected;
  - four threads store into, append to and measure the list fields of one object.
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


def _same(tmp_path: Path, src: str, args: list[str] | None = None) -> str:
    """The program built without CPython prints what CPython prints; returns that text."""
    p = _write(tmp_path, src)
    exe = aot.build(p, tmp_path / "prog_bin")
    cp = subprocess.run([sys.executable, str(p), *(args or [])], capture_output=True, text=True)
    r = _run_aot(exe, args or [])
    assert cp.returncode == 0, cp.stderr
    assert (r.returncode, r.stdout, r.stderr) == (0, cp.stdout, ""), r.stderr
    return r.stdout


def _messages(tmp_path: Path, source: str) -> str:
    with pytest.raises(aot.AotError) as raised:
        aot.generate(_write(tmp_path, source))
    return "\n".join(f"{f.rule}: {f.message}" for f in raised.value.findings)


USES = """
    class Node:
        __slots__ = ("nums", "ws", "flags")
        nums: list[int]
        ws: list[float]
        flags: list[bool]

        def __init__(self, key: int) -> None:
            self.nums = [key, key + 1]
            self.ws = []
            self.flags = [True]

        def total(self) -> int:
            self.nums.append(len(self.nums))
            self.nums[0] += 1
            t: int = 0
            for x in self.nums:
                t += x
            return t + self.nums[-1]


    def main() -> None:
        n: Node = Node(3)
        n.nums.append(9)
        n.nums[0] = 4
        n.ws.append(1.5)
        n.ws[0] *= 2.0
        n.flags.append(False)
        print(n.nums[1], len(n.nums), n.nums, sum(n.nums), n.ws, n.flags, max(n.nums), 9 in n.nums)
        tot: int = n.total()
        print(tot, n.nums.pop(), n.nums.index(9), n.ws[0] + 1.0)
        srt: list[int] = sorted(n.nums)
        tail: list[int] = n.nums[1:]
        print(srt, tail)
        xs: list[Node] = [n, Node(7)]
        xs[1].nums[1] = 70
        xs[1].nums.extend(n.nums)
        print(xs[1].nums, len(xs[1].ws), xs[0].flags[0])
        for v in xs[1].nums:
            print(v)
        try:
            print(n.nums[99])
        except IndexError as e:
            print("IndexError", e)
        n.nums = [1, 2, 3]
        n.ws = [0.5] * 2
        print(n.nums, n.ws)
        n.nums.clear()
        print(n.nums, len(n.nums))


    if __name__ == "__main__":
        main()
"""

SHARED = """
    import sys


    class Bag:
        __slots__ = ("nums", "peer")
        nums: list[int]
        peer: "Bag | None"

        def __init__(self) -> None:
            self.nums = []
            self.peer = None

        def swap(self) -> int:
            old: list[int] = self.nums
            self.nums = [7, 8]
            old.append(1)
            return len(old) + len(self.nums)


    def pick(bs: list[Bag], i: int) -> Bag:
        print("pick", i)
        return bs[i]


    def val(n: int) -> int:
        print("val", n)
        return n


    def run(n: int) -> int:
        a: Bag = Bag()
        b: Bag = Bag()
        a.peer = b
        b.peer = a
        bs: list[Bag] = [a, b]
        a.nums.append(val(1))
        pick(bs, 1).nums.append(val(2))
        pick(bs, 0).nums[val(0)] = val(3)
        pick(bs, 1).nums[0] += val(4)
        x3: int = val(3)
        print(x3 in a.nums, 9 not in a.nums, x3 + 1 in b.nums)
        alias: list[int] = a.nums
        alias.append(5)
        print(a.nums, b.nums, len(alias))
        b.nums = a.nums
        b.nums.append(6)
        print(a.nums, b.nums)
        sw: int = a.swap()
        print(sw, a.nums, b.nums)
        for i in range(n):
            bs[i % 2].nums.append(i)
            bs[i % 2].nums[0] = bs[(i + 1) % 2].nums[-1] + i
        try:
            pick(bs, 5).nums[0] = val(8)
        except IndexError as e:
            print("IndexError", e)
        try:
            a.nums[100] = val(6)
        except IndexError as e2:
            print("IndexError", e2)
        return sum(a.nums) + sum(b.nums) + min(a.nums) + len(b.nums)


    def main() -> None:
        n: int = int(sys.argv[1]) if len(sys.argv) > 1 else 5
        t: int = 0
        for _ in range(3):
            t += run(n)
        print(t)


    if __name__ == "__main__":
        main()
"""

THREADS = """
    import sys
    import threading


    class Bag:
        __slots__ = ("nums", "ws")
        nums: list[int]
        ws: list[float]

        def __init__(self, n: int) -> None:
            self.nums = [0] * n
            self.ws = []


    def work(b: Bag, me: int, n: int, seen: list[int]) -> None:
        acc: int = 0
        for i in range(n):
            b.nums[me] += 1
            b.nums.append(i)
            b.ws.append(0.5)
            acc += len(b.nums) % 2 + b.nums[(me + 1) % 4] % 2
            if i % 100 == 0:
                acc += sum(b.nums) % 2
        seen.append(acc % 2)


    def main() -> None:
        n: int = int(sys.argv[1])
        b: Bag = Bag(4)
        seen: list[int] = []
        ts: list[threading.Thread] = []
        for k in range(4):
            ts.append(threading.Thread(target=work, args=(b, k, n, seen)))
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        print(b.nums[0] + b.nums[1] + b.nums[2] + b.nums[3], len(b.nums), len(b.ws), len(seen))


    if __name__ == "__main__":
        main()
"""

REBOUND = """
    class Bag:
        __slots__ = ("nums",)
        nums: list[int]

        def __init__(self) -> None:
            self.nums = [1, 2]

        def swap(self) -> int:
            self.nums = [7, 8]
            return 0


    def main() -> None:
        a: Bag = Bag()
        STATEMENT


    if __name__ == "__main__":
        main()
"""


def test_every_use_of_a_list_name_through_the_field(tmp_path: Path):
    out = _same(tmp_path, USES).splitlines()
    assert out[0] == "4 3 [4, 4, 9] 17 [3.0] [True, False] 9 True"
    assert "IndexError list index out of range" in out and out[-1] == "[] 0"


@pytest.mark.collector
def test_the_fields_list_is_shared_and_the_order_is_cpythons(tmp_path: Path):
    out = _same(tmp_path, SHARED, ["6"]).splitlines()
    assert out[:9] == ["val 1", "pick 1", "val 2", "val 3", "pick 0", "val 0", "pick 1", "val 4", "val 3"]
    assert "[3, 5] [6] 2" in out                    # a name bound to the field's list sees the append
    assert "[3, 5, 6] [3, 5, 6]" in out             # two fields holding one list
    assert "6 [7, 8] [3, 5, 6, 1]" in out           # a field rebound in a method: the old list stays with its holders
    assert "val 8" in out and out.index("val 8") < out.index("IndexError list index out of range")


@pytest.mark.collector
@pytest.mark.parametrize("stress", [False, True])
def test_a_cyclic_pair_holding_lists_is_collected(tmp_path: Path, stress: bool):
    p = _write(tmp_path, SHARED)
    defines = ("TPA_GC_STATS",) + (("TPA_GC_STRESS",) if stress else ())
    exe = aot.build(p, tmp_path / "pair_bin", defines=defines)
    r = _run_aot(exe, ["6"])
    assert r.returncode == 0, r.stderr
    m = STATS.search(r.stderr)
    assert m is not None, r.stderr
    collections, freed, exit_freed, remaining = (int(x) for x in m.groups())
    assert remaining == 0 and freed + exit_freed == 6       # three runs of two bags


def test_a_field_read_after_a_call_in_one_statement_is_refused(tmp_path: Path):
    # CPython prints `0 [7, 8]`: swap() runs before the field is read. Holding the list first would print [1, 2].
    msg = _messages(tmp_path, REBOUND.replace("STATEMENT", "print(a.swap(), a.nums)"))
    assert "`a.nums` cannot be held in a temporary here" in msg and "x = a.nums" in msg


def test_the_same_program_with_the_call_in_its_own_statement(tmp_path: Path):
    body = "s: int = a.swap()\n        print(s, a.nums, len(a.nums), a.nums[0] + a.nums[1])"
    assert _same(tmp_path, REBOUND.replace("STATEMENT", body)) == "0 [7, 8] 2 15\n"


def test_a_str_is_not_stored_into_an_item_of_a_list_of_int_field(tmp_path: Path):
    msg = _messages(tmp_path, REBOUND.replace("STATEMENT", 'a.nums[0] = "x" + str(1)'))
    assert "the value stored into an item of a list field is an int, a float or a bool" in msg


def test_four_threads_use_the_list_fields_of_one_object(tmp_path: Path):
    assert _same(tmp_path, THREADS, ["500"]) == "2000 2004 2000 4\n"
