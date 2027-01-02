"""`typedpython spec --prove` (#736 stage 3, SPEC N-18): what is proved for every value, and that nothing false ever is."""
from __future__ import annotations

import importlib.util
import itertools
import random
import sys
from pathlib import Path

import pytest

from typedpython import spec_compiled
from typedpython.__main__ import main
from typedpython.spec.core import Rejected
from typedpython.spec_linear import Lin, check, refute

HEAD = "from typedpython.spec import assume, spec\n\n\n"


def load(tmp_path: Path, text: str):
    path = tmp_path / f"spec_{abs(hash(text))}.py"
    path.write_text(HEAD + text, encoding="utf-8")
    found = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(found)
    sys.modules[path.stem] = module
    found.loader.exec_module(module)
    return module


def answer(tmp_path: Path, text: str, name: str = "s"):
    return spec_compiled.proof(getattr(load(tmp_path, text), name))


PROVED = {
    "a rounded half": """
def half(n: int) -> int:
    return n // 2 if n >= 0 else -(-n // 2)

def s(n: int) -> None:
    h = half(n)
    assert -1 <= n - 2 * h <= 1
    assert (h >= 0) == (n >= 0) or h == 0
""",
    "a rest": """
def s(n: int) -> None:
    assert n % 8 == n & 7
    assert n == (n >> 3) * 8 + n % 8
    assert 0 <= n % 8 < 8
    assert -3 < n % -3 <= 0
""",
    "a loop that counts": """
def s(n: int) -> None:
    i = 0
    while i < n:
        i += 1
    assert i == n or (n < 0 and i == 0)
""",
    "two names in step": """
def s(n: int) -> None:
    assume(n >= 0)
    total = 0
    for i in range(n):
        total += 3
    assert total == 3 * n
""",
    "a loop that is left": """
def first(n: int, k: int) -> int:
    for i in range(0, n, 2):
        if i >= k:
            return i
    return -1

def s(n: int, k: int) -> None:
    at = first(n, k)
    assert at == -1 or k <= at < n
""",
    "down": """
def s(n: int) -> None:
    assume(n > 0)
    k = n
    turns = 0
    while k > 0:
        k -= 3
        turns += 1
    assert -3 < k <= 0 and turns * 3 == n - k
""",
    "down by two": """
def s(n: int) -> None:
    assume(n >= 0 and n % 2 == 0)
    while n != 0:
        n -= 2
    assert n == 0
""",
    "a loop in a loop": """
def s(n: int) -> None:
    assume(n >= 0)
    count = 0
    for i in range(n):
        j = 0
        while j < 4:
            j += 1
            count += 1
    assert count == 4 * n
""",
    "the largest of a list": """
def largest(xs: list[int]) -> int:
    best = xs[0]
    for x in xs:
        if x > best:
            best = x
    return best

def s(xs: list[int]) -> None:
    assume(len(xs) > 0)
    assert largest(xs) >= xs[0]
""",
    "the largest of all": """
def largest(xs: list[int]) -> int:
    best = xs[0]
    for x in xs:
        if x > best:
            best = x
    return best

def s(xs: list[int]) -> None:
    assume(len(xs) > 0)
    best = largest(xs)
    for x in xs:
        assert x <= best
""",
    "what is kept": """
def over(xs: list[int], low: int) -> list[int]:
    return [x for x in xs if x > low]

def s(xs: list[int], low: int) -> None:
    found = over(xs, low)
    found.sort()
    for x in found:
        assert x > low
""",
    "a place for each": """
def s(n: int, i: int) -> None:
    assume(0 <= i < n)
    a = [0] * n
    a[i] = 5
    for x in a:
        assert 0 <= x <= 5
    b = [7, 8]
    b.append(n)
    assert b[1] == 8 and b[2] == n
""",
    "a list that grows": """
def evens(xs: list[int]) -> list[int]:
    out: list[int] = []
    for i in range(len(xs)):
        if xs[i] % 2 == 0:
            out.append(xs[i])
    return out

def s(xs: list[int]) -> None:
    n = len(xs)
    found = evens(xs)
    assert len(found) <= n and len(xs) == n
""",
    "two names of one list": """
def push(xs: list[int], x: int) -> None:
    xs.append(x)

def s(xs: list[int], x: int) -> None:
    ys = xs
    n = len(xs)
    push(ys, x)
    push(xs, x)
    assert len(ys) == n + 2 and len(xs) == n + 2
""",
    "a search by halves": """
def find(xs: list[int], x: int) -> int:
    low = 0
    high = len(xs)
    while low < high:
        mid = (low + high) // 2
        if xs[mid] < x:
            low = mid + 1
        else:
            high = mid
    return low

def s(xs: list[int], x: int) -> None:
    assert 0 <= find(xs, x) <= len(xs)
""",
    "slices": """
def s(xs: list[int], n: int) -> None:
    assume(n >= 0)
    a = xs[:n]
    b = xs[n:]
    assert len(a) + len(b) == len(xs)
    assert len(a) <= n
""",
    "a place read twice": """
def s(xs: list[int], i: int) -> None:
    assume(0 <= i < len(xs))
    assert xs[i] == xs[i]
    xs[i] = 3
    assert len(xs) > i
""",
    "exceptions": """
def s(a: int, b: int) -> None:
    try:
        q = a % b
    except ZeroDivisionError:
        q = 0
        assert b == 0
    assert b <= 0 or 0 <= q < b
""",
    "bools": """
def s(a: bool, b: bool) -> None:
    assert (not (a and b)) == ((not a) or (not b))
    assert int(a) + int(b) <= 2
""",
    "clamp": """
def clamp(x: int, low: int, high: int) -> int:
    return min(max(x, low), high)

def s(x: int, low: int, high: int) -> None:
    assume(low <= high)
    y = clamp(x, low, high)
    assert low <= y <= high
    assert y == x or x < low or x > high
""",
}


@pytest.mark.parametrize("name", PROVED)
def test_proved(tmp_path, name):
    got = answer(tmp_path, PROVED[name])
    assert (got.status, got.detail) == ("proved", "") and (got.steps > 0 or name in ("bools", "two names of one list"))


NOT = {
    "false": "def s(n: int) -> None:\n    assert n * 2 != 2 ** 70\n",
    "false far away": "def s(n: int) -> None:\n    assert n < 10 ** 30\n",
    "an exception": "def s(n: int) -> None:\n    assert 10 // n <= 10\n",
    "no value meets it": "def s(n: int) -> None:\n    assume(n > 3 and n < 2)\n    assert n == 1000\n",
    "false after a loop": "def s(n: int) -> None:\n    i = 0\n    while i < n:\n        i += 2\n    assert i == n or n <= 0\n",
    "false in the last turn": "def s(n: int) -> None:\n    for i in range(n):\n        assert i < 1000000\n",
    "an empty list": "def s(xs: list[int]) -> None:\n    assert xs[0] == xs[0]\n",
    "a list changed meanwhile": "def s(xs: list[int], i: int) -> None:\n    assume(0 <= i < len(xs))\n    a = xs[i]\n    xs[0] = 5\n"
                                "    assert xs[i] == a\n",
    "changed by another name": "def s(xs: list[int]) -> None:\n    ys = xs\n    n = len(xs)\n    ys.append(1)\n    assert len(xs) == n\n",
    "emptied in a loop": "def s(xs: list[int], n: int) -> None:\n    assume(len(xs) > 0)\n    for i in range(n):\n        if i == 7:\n"
                         "            xs.clear()\n    assert xs[0] == xs[0]\n",
    "the largest but one": "def largest(xs: list[int]) -> int:\n    best = xs[0]\n    for i in range(len(xs) - 1):\n"
                           "        if xs[i] > best:\n            best = xs[i]\n    return best\n\n"
                           "def s(xs: list[int]) -> None:\n    assume(len(xs) > 0)\n    best = largest(xs)\n    for x in xs:\n"
                           "        assert x <= best\n",
    "one that is stored": "def s(n: int) -> None:\n    assume(n > 2)\n    a = [0] * n\n    a[1] = n\n    for x in a:\n        assert x <= 2\n",
    "past the end": "def s(xs: list[int]) -> None:\n    for i in range(len(xs)):\n        assert xs[i + 1] == xs[i + 1]\n",
    "a list of text": "def s(xs: list[str]) -> None:\n    assert len(xs) >= 0\n",
    "a float": "def s(x: float) -> None:\n    assert x == x\n",
    "a function that calls itself": "def f(n: int) -> int:\n    return 0 if n <= 0 else f(n - 1)\n\ndef s(n: int) -> None:\n    assert f(n) == 0\n",
}


@pytest.mark.parametrize("name", NOT)
def test_not_proved(tmp_path, name):
    got = answer(tmp_path, NOT[name])
    assert got.status == "not-proved" and got.detail


def test_a_loop_that_may_not_end(tmp_path):
    """Nothing is false after a loop that never ends: the proof names the loop."""
    got = answer(tmp_path, """
def s(n: int) -> None:
    i = n
    while i != 0:
        i -= 2
    assert i == 0
""")
    assert (got.status, got.detail) == ("conditional", "the loop in `s` ends")
    got = answer(tmp_path, "def s(n: int) -> None:\n    while n == n:\n        pass\n    assert False\n")
    assert got.status == "not-proved"


def test_another_thread(tmp_path):
    got = answer(tmp_path, """
import threading

class Box:
    def __init__(self) -> None:
        self.n = 0

def put(b: Box) -> None:
    b.n = 1

def s(n: int) -> None:
    b = Box()
    t = threading.Thread(target=put, args=(b,))
    t.start()
    before = b.n
    after = b.n
    t.join()
    assert before == after
""")
    assert got.status == "not-proved"


def test_the_checker_refuses_a_wrong_step():
    facts = [Lin({"x": 1}, 1), Lin({"x": -1})]                  # x <= -1 and x >= 0
    steps = refute(facts)
    assert steps and check(facts, steps)
    for wrong in ([], [(((0, 1), (1, 2)), 1)], [(((0, -1), (1, -1)), 1)], [(((0, 1), (7, 1)), 1)], [(((0, 1), (1, 1)), 0)],
                  [(((0, 1),), 2)]):
        assert not check(facts, wrong)
    assert refute([Lin({"x": 2}, -1), Lin({"x": -2}, 1)]) is not None           # 2x == 1
    assert refute([Lin({"x": 1}, -1), Lin({"x": -1}, 1)]) is None


def made(rng: random.Random) -> str:
    """A small spec that may be true or false."""
    def term(names: list[str]) -> str:
        return rng.choice([rng.choice(names), str(rng.randint(-4, 4)), f"{rng.choice(names)} {rng.choice('+-')} {rng.randint(0, 3)}",
                           f"{rng.choice(names)} % {rng.choice([2, 3, -3])}", f"{rng.choice(names)} // {rng.choice([2, 3, -2])}",
                           f"({rng.choice(names)} & 3)", f"{rng.choice([2, 3, -1])} * {rng.choice(names)}"])

    def test(names: list[str]) -> str:
        one = f"{term(names)} {rng.choice(['<', '<=', '==', '!=', '>', '>='])} {term(names)}"
        return rng.choice([one, one, f"not ({one})", f"{one} {rng.choice(['and', 'or'])} {term(names)} <= {term(names)}"])

    names = ["a", "b"]
    lines = [f"assume({test(names)})"] * (rng.random() < 0.3)
    for _ in range(rng.randint(1, 3)):
        kind = rng.randrange(5)
        if kind == 0:
            lines.append(f"x = {term(names)}")
        elif kind == 1:
            lines += [f"x = {term(names)}", f"if {test(names)}:", f"    x = {term([*names, 'x'])}"]
        elif kind == 2:
            lines += [f"x = {term(names)}", f"for i in range({term(names)}, {term(names)}, {rng.choice([1, 2, -1, 3])}):",
                      f"    if {test([*names, 'x', 'i'])}:", f"        {rng.choice(['continue', 'break', 'x += 2'])}",
                      f"    x {rng.choice(['+=', '-='])} {rng.randint(1, 3)}"]
        elif kind == 3:
            lines += [f"x = {term(names)}", f"while x < {term(['a', 'b'])}:", f"    x += {rng.randint(1, 3)}"]
        else:
            lines += ["try:", f"    x = {term(names)} {rng.choice(['%', '//'])} {rng.choice(names)}", "except ZeroDivisionError:",
                      f"    x = {term(names)}"]
        names = ["a", "b", "x"]
    lines.append(f"assert {test(names)}")
    return "def s(a: int, b: int) -> None:\n" + "".join(f"    {line}\n" for line in lines)


def made_with_list(rng: random.Random) -> str:
    """As `made`, with a list."""
    lines = []
    lists = ["xs"]
    number = lambda: rng.choice(["a", "0", "1", "len(xs)", "len(xs) - 1", "-1", "a + 1", "n"])      # noqa: E731
    for _ in range(rng.randint(2, 4)):
        kind, one = rng.randrange(7), rng.choice(lists)
        if kind == 0 and len(lists) == 1:
            lines.append(rng.choice(["ys = xs", f"ys = xs[{number()}:]", f"ys = xs[:{number()}]", f"ys = [3] * {number()}", "ys = [1, 2]"]))
            lists.append("ys")
        elif kind == 1:
            lines += [f"if {number()} < len({one}):", f"    {one}.append({number()})"]
        elif kind == 2:
            lines += [f"if len({one}) > {rng.randint(0, 2)}:", f"    {rng.choice([f'{one}.pop()', f'del {one}[0]', f'{one}[1] = a'])}"]
        elif kind == 3:
            lines += [f"for i in range({number()}):", f"    if i < {rng.randint(0, 3)}:", f"        {one}.append(i)"]
        elif kind == 4:
            lines += [f"for v in {one}:", "    if v > n:", "        n += 1"]
        elif kind == 5:
            lines += [f"while len({one}) > {rng.randint(0, 2)}:", f"    {one}.pop()"]
        else:
            lines += ["try:", f"    n = {one}[{number()}]", "except IndexError:", f"    n = len({one})"]
    lines.append("assert " + rng.choice([f"len({rng.choice(lists)}) {rng.choice(['<=', '>=', '=='])} {rng.choice(['0', '1', '2', 'size', 'size + 1', f'len({rng.choice(lists)})'])}",
                                         f"n {rng.choice(['<=', '>='])} {number()}", "all", f"{rng.choice(lists)}[0] == {rng.choice(lists)}[0]"]))
    if lines[-1] == "assert all":
        lines[-1:] = [f"for v in {rng.choice(lists)}:", f"    assert v {rng.choice(['<=', '>='])} {rng.choice(['n', 'a', 'size', '3', '-1'])}"]
        if rng.random() < 0.5:
            lines[-2:-2] = [f"for v in {lines[-2].split()[-1]}", f"    if v {rng.choice(['<', '>'])} n:", "        n = v"]
    return "def s(xs: list[int], a: int) -> None:\n    n = 0\n    size = len(xs)\n" + "".join(f"    {line}\n" for line in lines)


@pytest.mark.parametrize("seed", range(3))
def test_what_is_proved_of_a_list_is_true(tmp_path, seed):
    rng = random.Random(seed)
    for _ in range(8):
        text = made_with_list(rng)
        function = load(tmp_path, text).s
        if spec_compiled.proof(function, 3.0).status != "not-proved":
            for size, a in itertools.product(range(5), range(-4, 6)):
                try:
                    function([(7 * k + a) % 5 - 1 for k in range(size)], a)
                except Exception as e:      # noqa: BLE001
                    pytest.fail(f"proved, but not for a list of {size} and {a} ({type(e).__name__}):\n{text}")


@pytest.mark.parametrize("seed", range(4))
def test_what_is_proved_is_true(tmp_path, seed):
    """Small specs made by chance: one that is proved holds for every pair from -7 to 7."""
    rng = random.Random(seed)
    for _ in range(6):
        text = made(rng)
        function = load(tmp_path, text).s
        got = spec_compiled.proof(function, 3.0)
        if got.status == "not-proved":
            continue
        for a, b in itertools.product(range(-7, 8), repeat=2):
            try:
                function(a, b)
            except Rejected:
                pass
            except Exception as e:      # noqa: BLE001
                pytest.fail(f"proved, but not for {a}, {b} ({type(e).__name__}):\n{text}")


def test_the_command(tmp_path, capsys):
    path = tmp_path / "spec_it.py"
    path.write_text(HEAD + """
@spec("a rest is small", id="A-1")
def small(n: int) -> None:
    assert 0 <= n % 5 < 5


@spec("zero is reached", id="A-2")
def reached(n: int) -> None:
    assume(0 <= n < 1000 and n % 2 == 0)
    while n != 0:
        n -= 2
    assert n == 0


@spec("a product of two equal signs", id="A-3")
def signs(a: int, b: int) -> None:
    assume(a > 0 and b > 0)
    assert a * b > 0


@spec("wrong", id="A-4")
def wrong(n: int) -> None:
    assert n % 5 < 4
""", encoding="utf-8")
    assert main(["spec", str(path), "--prove", "--seed", "3"]) == 1
    out = capsys.readouterr().out
    rows = {line.split()[0]: line for line in out.splitlines() if line.strip().startswith("A-")}
    assert "PROVED " in rows["A-1"] and "VIOLATED" in rows["A-4"].upper()
    assert "tested" in rows["A-3"] and "not proved: it was not shown that every `assert` holds" in out
    assert "trusted: the step from Python to the IR" in out
