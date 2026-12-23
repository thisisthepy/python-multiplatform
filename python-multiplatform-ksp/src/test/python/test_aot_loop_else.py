"""#443: `else` on a loop in the AOT mode (typedpython/loopelse.py): it runs when no `break` of the loop ended it."""
from __future__ import annotations

import random
from pathlib import Path

import pytest

from test_aot_tier_s1 import _compare, _write
from typedpython import aot

MAIN = '\n\nif __name__ == "__main__":\n    main()\n'

FORMS = '''
def primes(n: int) -> list[int]:
    out: list[int] = []
    for i in range(2, n):
        for d in out:
            if i % d == 0:
                break
        else:
            out.append(i)
    return out


def whiles(n: int) -> int:
    k = 0
    while n > 0:
        n -= 1
        if n == 5:
            continue
        if n == 2:
            break
        k += 1
    else:
        k += 100
    while True:
        k += 1
        if k > 200:
            break
    else:
        k = -1
    return k


def index(xs: list[int], v: int) -> int:
    for i in range(len(xs)):
        if xs[i] == v:
            r = i
            break
    else:
        r = -1
    return r


def need(xs: list[str], v: str) -> str:
    for x in xs:
        if x.startswith(v):
            hit = x             # assigned on every way to the return: the `else` leaves
            break
    else:
        raise ValueError("no " + v)
    return hit + "!"


def forms(d: dict[str, int], xs: list[int], ys: list[str]) -> str:
    log = ""
    for k in d:
        if k == "z":
            break
    else:
        log += "d"
    for k, v in d.items():
        if v == 2:
            break
    else:
        log += "i"
    for a, b in zip(xs, ys):
        if a == 9:
            break
    else:
        log += "z"
    for n, y in enumerate(ys):
        if n == 1:
            break
    else:
        log += "n"
    for c in "abc":
        if c == ys[0]:
            break
    else:
        log += "s"
    twice = [y * 2 for y in xs]
    for x in twice:
        if x == 18:
            break
    else:
        log += "c"
    for r in reversed(xs):
        pass
    else:
        log += "r"
    return log


def main() -> None:
    ps = primes(40)
    for p in ps:
        print(p, whiles(p % 8))
    some = [1, 2, 3]
    none: list[int] = []
    print(index(some, 3), index(some, 9), index(none, 1))
    words = ["ab", "cd"]
    print(need(words, "c"))
    try:
        print(need(words, "z"))
    except ValueError as e:
        print(e)
    d = {"a": 1}
    xs = [1, 2]
    ys = ["p"]
    print(forms(d, xs, ys))
    d["z"] = 2
    xs[0] = 9
    ys[0] = "b"
    ys.append("q")
    print(forms(d, xs, ys))
'''


def test_every_loop_with_an_else(tmp_path: Path):
    entry = '\n\nif __name__ == "__main__":\n    main()\n    for i in range(3):\n        if i == 5:\n            break\n    else:\n        print("end")\n'
    _compare(tmp_path, FORMS + entry, [()])


LEAVING = '''
def leaves(xs: list[int]) -> str:
    log = ""
    for x in xs:
        try:
            if x == 1:
                break
            if x == 2:
                raise KeyError("two")
            if x == 3:
                return log + "returned"
        except KeyError:
            log += "k"
        finally:
            log += "f"
    else:
        log += "e"
    return log


def stopped(n: int) -> str:
    """The `finally` raises, so the `break` never happens: the loop goes on, and ends."""
    log = ""
    for i in range(n):
        try:
            try:
                break
            finally:
                raise ValueError("no")
        except ValueError:
            log += "h"
    else:
        log += "else"
    return log


def outward(n: int) -> str:
    """A `break` in the `else` of an inner loop is one of the outer loop."""
    log = ""
    for i in range(n):
        for j in range(3):
            if j == i:
                break
        else:
            log += "out;"
            break
        log += str(i)
    else:
        log += "else;"
    return log


def main() -> None:
    for m in range(5):
        one = [0, m, 0]
        print(leaves(one), stopped(m), outward(m))
''' + MAIN


def test_ways_out_of_the_loop(tmp_path: Path):
    _compare(tmp_path, LEAVING, [()])


def _program(seed: int) -> str:
    """Functions of random loops, `else`s, `try`s and ways out; each logs its path."""
    rnd = random.Random(seed)
    count = 0

    def block(depth: int, loop: bool, pad: str) -> list[str]:
        nonlocal count
        out = []
        for _ in range(rnd.randint(1, 3)):
            count += 1
            out.append(f'{pad}log += "{count},"')
            kind = rnd.choice(["for", "while", "try", "if", "if"]) if depth else "if"
            if kind == "if":
                ways = ["return log", "raise ValueError(log)"] + ["break", "break", "break", "continue"] * loop
                out += [f"{pad}if (n + {rnd.randint(0, 9)} + len(log)) % {rnd.randint(2, 5)} == 0:", f"{pad}    {rnd.choice(ways)}"]
            elif kind == "try":
                out += [f"{pad}try:", *block(depth - 1, loop, pad + "    ")]
                if rnd.random() < .6:
                    out += [f"{pad}except ValueError:", f'{pad}    log += "x,"']
                    if rnd.random() < .5:
                        out += [f"{pad}finally:", f'{pad}    log += "f,"']
                else:
                    out += [f"{pad}finally:", f'{pad}    log += "g,"']
            else:
                var = f"i{count}"
                if kind == "for":
                    out += [f"{pad}for {var} in range({rnd.randint(0, 3)}):", *block(depth - 1, True, pad + "    ")]
                else:
                    out += [f"{pad}{var} = {rnd.randint(0, 3)}", f"{pad}while {var} > 0:", f"{pad}    {var} -= 1",
                            *block(depth - 1, True, pad + "    ")]
                if rnd.random() < .8:
                    out += [f"{pad}else:", *block(depth - 1, loop, pad + "    ")]
        return out
    parts, calls = [], []
    for k in range(12):
        parts.append(f"def f{k}(n: int) -> str:\n    log = \"\"\n" + "\n".join(block(3, False, "    ")) + "\n    return log\n")
        calls.append(f"        try:\n            print({k}, n, f{k}(n))\n        except ValueError as e:\n            print({k}, n, \"raised\", e)")
    return "\n\n".join(parts) + "\n\ndef main() -> None:\n    for n in range(6):\n" + "\n".join(calls) + "\n" + MAIN


@pytest.mark.parametrize("seed", range(4))
def test_random_loops_take_cpythons_path(tmp_path: Path, seed: int):
    source = _program(seed)
    assert source.count("else:") > 10
    _compare(tmp_path, source, [()])


UNASSIGNED = '''
def f(xs: list[int]) -> int:
    for x in xs:
        if x == 1:
            r = 5
            break
        if x == 2:
            break
    else:
        return 0
    return r


def main() -> None:
    xs = [2]
    print(f(xs))
''' + MAIN


def test_a_name_one_break_leaves_unassigned_is_refused(tmp_path: Path):
    """`r` is assigned before one `break` and not before the other: CPython raises UnboundLocalError here."""
    with pytest.raises(aot.AotError) as raised:
        aot.generate(_write(tmp_path, UNASSIGNED))
    assert "`r`" in str(raised.value) or "'r'" in str(raised.value), str(raised.value)
