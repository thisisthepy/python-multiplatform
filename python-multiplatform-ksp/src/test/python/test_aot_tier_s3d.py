"""TypedPython AOT, tier S step 3d (PR-S3d, #443): user exception classes (docs/design/typedpython-aot.md 4.3.3 "S3d as
built"; agent proposal, not owner-confirmed). Single inheritance from the allowed built-ins or another user exception class,
scalar and `str` fields, `__init__` with `super().__init__(...)`, no `__str__` override, `raise E(...)`, `except E as e`,
`e.field`, `isinstance(e, E)`, the uncaught `Class: text` line, and `last_error` names in a library.

Every program is differential: built with the AOT mode and run beside the reference CPython on the same arguments; the exit
status, standard output (bytes) and the last line of standard error are compared (owner decision D4: no traceback lines).
Red before S3d: every program with a user exception class was refused (`aot/class`, a base class).
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from test_aot_tier_s1 import _compare, _env, _last, _need_cc, _write
from typedpython import aot, aotexc

# --- the corpus -----------------------------------------------------------------------------------------------------

# Each program reads `sys.argv[1]` (a case number) and prints what it caught. (name, source)
PROGRAMS: dict[str, str] = {}

PROGRAMS["basic"] = '''
import sys


class CodeError(Exception):
    code: int

    def __init__(self, code: int):
        self.code = code


class NoInit(Exception):
    pass


class WithMsg(ValueError):
    detail: str
    weight: float
    flag: bool
    note: str | None

    def __init__(self, msg: str, detail: str, weight: float, flag: bool):
        super().__init__(msg)
        self.detail = detail
        self.weight = weight
        self.flag = flag
        self.note = None


def case(k: int) -> int:
    if k == 0:
        raise CodeError(7)
    if k == 1:
        raise NoInit
    if k == 2:
        raise NoInit()
    if k == 3:
        raise NoInit("plain")
    if k == 4:
        raise WithMsg("msg " + str(k), "d", 2.5, True)
    if k == 5:
        raise CodeError(-3)
    return k


def main() -> None:
    k = int(sys.argv[1])
    try:
        print("result", case(k))
    except CodeError as e:
        print("CodeError", e.code, str(e), repr(e), f"{e}", f"{e!r}", type(e).__name__)
        print(e)
    except NoInit as e:
        print("NoInit", str(e), repr(e), type(e).__name__, isinstance(e, NoInit), isinstance(e, Exception))
    except WithMsg as e:
        print("WithMsg", e.detail, e.weight, e.flag, e.note is None, str(e), repr(e), isinstance(e, ValueError))
    print("after")


if __name__ == "__main__":
    main()
'''

PROGRAMS["hierarchy"] = '''
import sys


class AppError(Exception):
    where: str

    def __init__(self, where: str):
        self.where = where


class DbError(AppError):
    table: str
    rows: int

    def __init__(self, where: str, table: str, rows: int):
        super().__init__(where)
        self.table = table
        self.rows = rows


class LockError(DbError):
    attempts: int

    def __init__(self, table: str, attempts: int):
        super().__init__("lock", table, attempts * 2)
        self.attempts = attempts


class NetError(AppError):
    pass


def boom(k: int) -> int:
    if k == 0:
        raise AppError("top")
    if k == 1:
        raise DbError("db", "users", 3)
    if k == 2:
        raise LockError("orders", 4)
    if k == 3:
        raise NetError("net")
    if k == 4:
        raise ValueError("builtin")
    return 100 // (k - 5)


def run(k: int) -> None:
    try:
        boom(k)
    except LockError as e:
        print("lock", e.where, e.table, e.rows, e.attempts, str(e), repr(e))
    except DbError as e:
        print("db", e.where, e.table, e.rows, str(e), repr(e), isinstance(e, LockError), isinstance(e, AppError))
    except AppError as e:
        print("app", e.where, str(e), repr(e), type(e).__name__, isinstance(e, DbError), isinstance(e, (NetError, DbError)))
    except ValueError as e:
        print("value", str(e))
    except Exception as e:
        print("other", type(e).__name__, str(e))
    print("done", k)


def main() -> None:
    run(int(sys.argv[1]))


if __name__ == "__main__":
    main()
'''

PROGRAMS["builtin_bases"] = '''
import sys


class BadValue(ValueError):
    pass


class BadIndex(IndexError):
    n: int

    def __init__(self, n: int):
        self.n = n


class Div(ZeroDivisionError):
    pass


class Over(OverflowError):
    pass


class Arith(ArithmeticError):
    pass


class Look(LookupError):
    pass


class Typ(TypeError):
    pass


class Run(RuntimeError):
    pass


class Assrt(AssertionError):
    pass


def boom(k: int) -> None:
    if k == 0:
        raise BadValue("v")
    if k == 1:
        raise BadIndex(9)
    if k == 2:
        raise Div("d")
    if k == 3:
        raise Over
    if k == 4:
        raise Arith("a")
    if k == 5:
        raise Look("l")
    if k == 6:
        raise Typ()
    if k == 7:
        raise Run("r")
    if k == 8:
        raise Assrt("x")


def main() -> None:
    k = int(sys.argv[1])
    try:
        boom(k)
    except ValueError as e:
        print("ValueError", str(e), repr(e), type(e).__name__, isinstance(e, BadValue))
    except LookupError as e:
        print("LookupError", str(e), repr(e), isinstance(e, IndexError), isinstance(e, BadIndex), isinstance(e, KeyError))
    except ArithmeticError as e:
        print("ArithmeticError", str(e), repr(e), isinstance(e, ZeroDivisionError), isinstance(e, Div), isinstance(e, Over))
    except (TypeError, RuntimeError) as e:
        print("TypeRuntime", str(e), repr(e), type(e).__name__)
    except Exception as e:
        print("Exception", str(e), repr(e), isinstance(e, AssertionError), isinstance(e, Assrt))
    print("done")


if __name__ == "__main__":
    main()
'''

PROGRAMS["args_rule"] = '''
import sys


class Plain(Exception):
    pass


class IntArg(Exception):
    code: int

    def __init__(self, code: int):
        self.code = code


class FloatArg(Exception):
    def __init__(self, x: float):
        self.x = x


class BoolArg(Exception):
    def __init__(self, b: bool):
        self.b = b


class Two(Exception):
    a: int
    b: str

    def __init__(self, a: int, b: str):
        self.a = a
        self.b = b


class Three(ValueError):
    def __init__(self, a: str, b: float, c: bool):
        self.a = a


class Reset(Exception):
    code: int

    def __init__(self, code: int, extra: str):
        super().__init__("reset " + str(code))
        self.code = code


class Reset2(Exception):
    def __init__(self, a: int, b: int):
        super().__init__(a, b)


class Reset0(Exception):
    def __init__(self, a: int):
        super().__init__()


class ResetInt(Exception):
    def __init__(self, a: int):
        super().__init__(a * 2)


class Sub(Reset):
    def __init__(self, c: int):
        super().__init__(c, "sub")


class Late(Exception):
    def __init__(self, a: int, flag: bool):
        if flag:
            super().__init__("flagged")
        self.a = a


def make(k: int) -> None:
    if k == 0:
        raise IntArg(5)
    if k == 1:
        raise FloatArg(2.5)
    if k == 2:
        raise BoolArg(True)
    if k == 3:
        raise Two(1, "x'y")
    if k == 4:
        raise Three("s", 1.5, False)
    if k == 5:
        raise Reset(3, "e")
    if k == 6:
        raise Reset2(1, 2)
    if k == 7:
        raise Reset0(1)
    if k == 8:
        raise ResetInt(21)
    if k == 9:
        raise Sub(4)
    if k == 10:
        raise Late(1, True)
    if k == 11:
        raise Late(1, False)
    if k == 12:
        raise Plain("a\\nb")
    if k == 13:
        raise Plain("\\u00e9\\U0001F600")
    if k == 14:
        raise Plain("")
    if k == 15:
        raise IntArg(-(2 ** 40))


def main() -> None:
    k = int(sys.argv[1])
    try:
        make(k)
    except Exception as e:
        print(k, "|", str(e), "|", repr(e), "|", type(e).__name__)
    print("done")


if __name__ == "__main__":
    main()
'''

PROGRAMS["uncaught"] = '''
import sys


class AppError(Exception):
    code: int

    def __init__(self, code: int):
        self.code = code


class Msg(ValueError):
    pass


class Deep(Msg):
    pass


def go(k: int) -> None:
    if k == 0:
        raise AppError(3)
    if k == 1:
        raise Msg
    if k == 2:
        raise Msg("a message")
    if k == 3:
        raise Deep("deep \\u00e9")
    if k == 4:
        raise Deep()
    if k == 5:
        raise Msg("x" * 2000)
    try:
        raise AppError(k)
    except AppError as e:
        raise Msg("wrapped " + str(e.code))


def main() -> None:
    print("start")
    go(int(sys.argv[1]))
    print("not reached")


if __name__ == "__main__":
    main()
'''

PROGRAMS["reraise"] = '''
import sys


class Inner(Exception):
    code: int

    def __init__(self, code: int):
        self.code = code


class Other(Inner):
    pass


def f(k: int) -> int:
    if k == 0:
        raise Inner(10)
    if k == 1:
        raise Other(11)
    if k == 2:
        raise ValueError("plain")
    return k


def middle(k: int) -> int:
    try:
        return f(k)
    except Exception as e:
        print("middle caught", type(e).__name__, str(e))
        raise


def middle2(k: int) -> int:
    try:
        return f(k)
    except Inner as e:
        print("middle2 caught", e.code)
        raise e


def outer(k: int, which: int) -> None:
    try:
        if which == 0:
            print(middle(k))
        else:
            print(middle2(k))
    except Other as o:
        print("other", o.code, isinstance(o, Inner))
    except Inner as i:
        print("inner", i.code, repr(i))
    except ValueError as v:
        print("value", v)
    print("outer done")


def main() -> None:
    outer(int(sys.argv[1]), int(sys.argv[2]))


if __name__ == "__main__":
    main()
'''

PROGRAMS["loops_and_leaks"] = '''
import sys


class Tick(Exception):
    n: int
    label: str

    def __init__(self, n: int, label: str):
        self.n = n
        self.label = label


class Tock(Tick):
    pass


def maybe(i: int) -> int:
    if i % 3 == 0:
        raise Tick(i, "t" + str(i))
    if i % 5 == 0:
        raise Tock(i, "k" + str(i))
    return i


def main() -> None:
    total = 0
    caught = 0
    for i in range(int(sys.argv[1])):
        try:
            total += maybe(i)
        except Tock as e:
            caught += e.n
            if e.label == "k25":
                continue
            total += len(e.label)
        except Tick as e:
            caught += 2 * e.n
            if e.n > 40:
                break
        finally_like = i
    print(total, caught)
    try:
        raise Tick(1, "x")
    except Tick:
        print("no bind")
    try:
        raise Tick(2, "y")
    except Tick as e:
        try:
            raise Tock(e.n + 1, e.label + "!")
        except Tick as f:
            print(f.n, f.label, e.n, e.label)


if __name__ == "__main__":
    main()
'''

PROGRAMS["methods_and_init_errors"] = '''
import sys


class Bad(Exception):
    num: int
    den: int

    def __init__(self, num: int, den: int):
        self.num = num
        self.den = 1000 // den

    def ratio(self) -> int:
        return self.num * self.den

    def describe(self, prefix: str) -> str:
        return prefix + str(self.num) + "/" + str(self.den)


class Worse(Bad):
    def extra(self) -> int:
        return self.ratio() + 1


def main() -> None:
    k = int(sys.argv[1])
    try:
        if k == 0:
            raise Bad(3, 5)
        if k == 1:
            raise Worse(4, 8)
        raise Bad(1, 0)
    except Worse as w:
        print("worse", w.extra(), w.describe("w:"), w.ratio())
    except Bad as b:
        print("bad", b.ratio(), b.describe("b:"), str(b), repr(b))
    except ZeroDivisionError as z:
        print("zero", z)


if __name__ == "__main__":
    main()
'''

PROGRAMS["tuples_and_nesting"] = '''
import sys


class Base(Exception):
    tag: str

    def __init__(self, tag: str):
        self.tag = tag


class A(Base):
    pass


class B(Base):
    pass


class C(Exception):
    pass


def raiser(k: int) -> None:
    if k == 0:
        raise A("a")
    if k == 1:
        raise B("b")
    if k == 2:
        raise C("c")
    if k == 3:
        raise KeyError("k")


def main() -> None:
    k = int(sys.argv[1])
    try:
        try:
            raiser(k)
        except (A, B) as e:
            print("AB", e.tag, type(e).__name__, isinstance(e, A))
            raise C("from " + e.tag)
        except (C, KeyError) as e:
            print("CK", type(e).__name__, str(e))
    except C as c:
        print("outer C", str(c))
    except Exception as e:
        print("outer", type(e).__name__)
    else:
        print("no outer")
    print("end")


if __name__ == "__main__":
    main()
'''

PROGRAMS["chaining"] = '''
import sys


class Low(Exception):
    pass


class High(Exception):
    why: str

    def __init__(self, why: str):
        self.why = why


def f(k: int) -> None:
    try:
        if k == 0:
            raise Low("low")
        if k == 1:
            raise ValueError("v")
        raise Low
    except Low as e:
        raise High("from " + str(e)) from e
    except ValueError:
        raise High("none") from None


def g(k: int) -> None:
    raise High("direct") from Low("c")


def main() -> None:
    k = int(sys.argv[1])
    try:
        if k == 3:
            g(k)
        else:
            f(k)
    except High as h:
        print("high", h.why, str(h), repr(h))
    print("done")
    f(k)


if __name__ == "__main__":
    main()
'''

PROGRAMS["bigint"] = '''
import sys


class Base(Exception):
    n: int

    def __init__(self, n: int):
        self.n = n


class Sub(Base):
    m: int

    def __init__(self, n: int, m: int):
        super().__init__(n * 3)
        self.m = m


def go(k: int) -> None:
    if k == 0:
        raise Base(10 ** 30)
    if k == 1:
        raise Sub(10 ** 25, 1)
    if k == 2:
        raise Sub(3, 2 ** 80)
    if k == 3:
        raise Base(-(2 ** 63))
    raise Sub(4, 5)


def main() -> None:
    try:
        go(int(sys.argv[1]))
    except Sub as s:
        print("sub", s.n, s.m, str(s), repr(s), s.n + 1)
    except Base as b:
        print("base", b.n, str(b), repr(b), b.n * 2)


if __name__ == "__main__":
    main()
'''

PROGRAMS["deep_frames"] = '''
import sys


class Down(Exception):
    depth: int
    path: str

    def __init__(self, depth: int, path: str):
        self.depth = depth
        self.path = path


def dive(n: int, path: str) -> int:
    if n == 0:
        raise Down(7, path)
    return dive(n - 1, path + "." + str(n)) + 1


def guarded(n: int) -> int:
    try:
        return dive(n, "p")
    except ZeroDivisionError:
        return -1


def main() -> None:
    total = 0
    for i in range(int(sys.argv[1])):
        try:
            total += guarded(i % 5)
        except Down as d:
            total += d.depth + len(d.path)
    print(total)
    guarded(2)


if __name__ == "__main__":
    main()
'''

CASES = {
    "chaining": [[str(i)] for i in range(4)],
    "bigint": [[str(i)] for i in range(5)],
    "deep_frames": [["0"], ["7"], ["300"]],
    "basic": [["0"], ["1"], ["2"], ["3"], ["4"], ["5"], ["6"]],
    "hierarchy": [[str(i)] for i in range(7)],
    "builtin_bases": [[str(i)] for i in range(10)],
    "args_rule": [[str(i)] for i in range(16)],
    "uncaught": [[str(i)] for i in range(7)],
    "reraise": [[str(k), str(w)] for k in range(4) for w in range(2)],
    "loops_and_leaks": [["0"], ["12"], ["60"]],
    "methods_and_init_errors": [["0"], ["1"], ["2"]],
    "tuples_and_nesting": [[str(i)] for i in range(5)],
}


@pytest.mark.parametrize("name", sorted(PROGRAMS))
def test_corpus_matches_cpython(tmp_path: Path, name: str):
    _compare(tmp_path, PROGRAMS[name], CASES[name], name=f"{name}.py")


def test_uncaught_final_line_names_the_class_as_cpython_does(tmp_path: Path):
    """A class of the entry module is `Class: text` (CPython prints no `__main__.`), the empty text just `Class`."""
    _need_cc()
    src = _write(tmp_path, PROGRAMS["uncaught"])
    exe = aot.build(src, tmp_path / "u_bin")
    got = {}
    for k in range(7):
        py = subprocess.run([sys.executable, str(src), str(k)], capture_output=True)
        nat = subprocess.run([str(exe), str(k)], capture_output=True, env=_env())
        assert nat.returncode == py.returncode == 1
        assert _last(nat.stderr) == _last(py.stderr)
        got[k] = _last(nat.stderr)
    assert got[0] == b"AppError: 3" and got[1] == b"Msg" and got[4] == b"Deep"
    assert got[6] == b"Msg: wrapped 6"


# --- the class table -------------------------------------------------------------------------------------------------

def test_class_ids_keep_every_subclass_range_contiguous():
    import ast
    tree = ast.parse(textwrap.dedent("""
        class A(ValueError): pass
        class B(A): pass
        class C(Exception): pass
        class D(ValueError): pass
        class E(B): pass
        class F(TypeError): pass
    """))
    assert aotexc.desugar(tree) == []
    u = aotexc.USER
    assert sorted(x.id for x in u.values()) == list(range(18, 24))
    assert (u["A"].id, u["A"].size) == (u["A"].id, 3)                 # A, B, E
    assert u["E"].id == u["B"].id + 1
    # every built-in class covers its built-in range and the contiguous block of the user classes below it
    for b in ("Exception", "ValueError", "TypeError", "LookupError"):
        ids = set()
        for a, n in aotexc.class_pairs(b):
            ids |= set(range(a, a + n))
        below = {x.id for x in u.values() if b in aotexc.ancestors(x.name)}
        assert below <= ids, (b, ids, below)
        assert ids - below == set(range(aotexc.ID[b], aotexc.ID[b] + aotexc.SIZE[b])), b
    assert {x.id for x in u.values() if "ValueError" in aotexc.ancestors(x.name)} == {
        u[n].id for n in ("A", "B", "D", "E")}


# --- refusals --------------------------------------------------------------------------------------------------------

def _findings(tmp_path: Path, classes: str, body: str = "    return 0\n") -> list[tuple[int, str]]:
    src = _write(tmp_path, "import sys\n\n\n" + classes + "\n\ndef f(x: int, s: str) -> int:\n" + body +
                 "\n\ndef main() -> None:\n    print(f(1, \"a\"))\n\n\nif __name__ == \"__main__\":\n    main()\n")
    with pytest.raises(aot.AotError) as raised:
        aot.generate(src)
    return [(f.line, f.rule) for f in raised.value.findings]


REFUSED = [
    # (classes, body of f, rule)
    ("class E(Exception):\n    def __str__(self) -> str:\n        return 'x'\n", "    raise E()\n", "aot/exc-override"),
    ("class E(Exception):\n    def __repr__(self) -> str:\n        return 'x'\n", "    raise E()\n", "aot/exc-override"),
    ("class E(Exception):\n    def m(self) -> int:\n        return 1\n\n\nclass G(E):\n    def m(self) -> int:\n        return 2\n",
     "    raise G()\n", "aot/exc-override"),
    ("class E(Exception):\n    def __del__(self) -> None:\n        pass\n", "    raise E()\n", "aot/exc-override"),
    ("class E(KeyError):\n    pass\n", "    raise E()\n", "aot/exc-base"),
    ("class E(OSError):\n    pass\n", "    raise E()\n", "aot/exc-base"),
    ("class E(BaseException):\n    pass\n", "    raise E()\n", "aot/exc-base"),
    ("class E(SystemExit):\n    pass\n", "    raise E()\n", "aot/exc-base"),
    ("class E(UnicodeError):\n    pass\n", "    raise E()\n", "aot/exc-base"),
    ("class E(StopIteration):\n    pass\n", "    raise E()\n", "aot/exc-base"),
    ("class E(KeyboardInterrupt):\n    pass\n", "    raise E()\n", "aot/exc-base"),
    ("class A(Exception):\n    pass\n\n\nclass B(Exception):\n    pass\n\n\nclass E(A, B):\n    pass\n", "    raise E()\n",
     "aot/exc-base"),
    ("class E(Exception, metaclass=type):\n    pass\n", "    raise E()\n", "aot/class"),
    ("class P:\n    x: int\n\n    def __init__(self, x: int):\n        self.x = x\n\n\nclass E(Exception):\n    p: P\n\n"
     "    def __init__(self, p: P):\n        self.p = p\n", "    return 0\n", "aot/exc-field"),
    ("class E(Exception):\n    xs: list[int]\n\n    def __init__(self, xs: list[int]):\n        self.xs = xs\n",
     "    return 0\n", "aot/exc-field"),
    ("class E(Exception):\n    def __init__(self, x: int):\n        self.x = x + 1\n", "    raise E(1)\n", "aot/exc-field"),
    ("class E(Exception):\n    args: int\n", "    raise E()\n", "aot/exc-field"),
    ("class E(Exception):\n    def __init__(self, x: int = 1):\n        self.x = x\n", "    raise E()\n", "aot/exc-init"),
    ("class E(Exception):\n    def __init__(self, *xs: int):\n        pass\n", "    raise E()\n", "aot/exc-init"),
    ("class E(Exception):\n    def __init__(self, x):\n        self.x = x\n", "    raise E(1)\n", "aot/exc-init"),
    ("class E(Exception):\n    def __init__(self, x: int):\n        self.y: int = x\n        return\n", "    raise E(1)\n",
     "aot/exc-init"),
    ("class E(Exception):\n    def __init__(self, x: int):\n        y = super()\n        self.x = x\n", "    raise E(1)\n",
     "aot/exc-init"),
    ("class E(Exception):\n    def __init__(self, x: int):\n        super().__init__(x=x)\n        self.x = x\n", "    raise E(1)\n",
     "aot/exc-args"),
    ("class E(Exception):\n    x: int\n\n    def __init__(self, x: int):\n        self.x = x\n", "    raise E(x=1)\n",
     "aot/exc-args"),
    ("class E(Exception):\n    pass\n", "    raise E('a', 'b')\n", "aot/exc-args"),
    ("class E(Exception):\n    pass\n", "    raise E(1)\n", "aot/exc-args"),
    ("class E(Exception):\n    x: int\n\n    def __init__(self, x: int):\n        self.x = x\n", "    raise E(1, 2)\n",
     "aot/call"),
    ("class E(Exception):\n    pass\n", "    e = E('a')\n    raise e\n", "aot/exc-type"),
    ("class E(Exception):\n    x: int\n\n    def __init__(self, x: int):\n        self.x = x\n",
     "    try:\n        raise E(1)\n    except E as e:\n        return len(e.args)\n    return 0\n", "aot/exc-use"),
    ("class E(Exception):\n    x: int\n\n    def __init__(self, x: int):\n        self.x = x\n\n\nclass G(E):\n    y: int\n\n"
     "    def __init__(self, x: int, y: int):\n        super().__init__(x)\n        self.y = y\n",
     "    try:\n        raise G(1, 2)\n    except E as e:\n        return e.y\n    return 0\n", "aot/exc-use"),
    ("class E(Exception):\n    pass\n", "    try:\n        raise E()\n    except E as e:\n        return e.nothing\n    return 0\n",
     "aot/exc-use"),
    ("class E(Exception):\n    x: int\n\n    def __init__(self, x: int):\n        self.x = x\n",
     "    try:\n        raise E(1)\n    except Exception as e:\n        return e.x\n    return 0\n", "aot/exc-use"),
    ("class E(Exception):\n    pass\n", "    try:\n        raise E()\n    except E as e:\n        z = e\n    return 0\n",
     "aot/exc-use"),
    ("class E(Exception):\n    pass\n", "    try:\n        raise E()\n    except E as e:\n        pass\n    return len(str(e))\n",
     "aot/exc-name"),
    ("class E(Exception):\n    pass\n", "    raise ValueError('x') from E()\n", "aot/exc-type"),
    ("class E(Exception):\n    pass\n\n\nclass E(ValueError):\n    pass\n", "    raise E()\n", "aot/redefinition"),
]


@pytest.mark.parametrize("classes,body,rule", REFUSED, ids=[f"{i}-{r[2]}" for i, r in enumerate(REFUSED)])
def test_refusals(tmp_path: Path, classes: str, body: str, rule: str):
    found = _findings(tmp_path, classes, body)
    assert any(r == rule for _, r in found), found


def test_a_refusal_names_the_line_of_the_class(tmp_path: Path):
    found = _findings(tmp_path, "class E(Exception):\n    def __str__(self) -> str:\n        return 'x'\n", "    raise E()\n")
    assert (5, "aot/exc-override") in found, found


# --- the check command and the library --------------------------------------------------------------------------------

def test_aot_check_accepts_user_exception_classes(tmp_path: Path):
    from typedpython import aotcheck
    ok = tmp_path / "ok.py"
    ok.write_text("class E(ValueError):\n    code: int\n\n    def __init__(self, code: int):\n        self.code = code\n\n\n"
                  "def f(x: int) -> int:\n    try:\n        raise E(x)\n    except E as e:\n        return e.code\n")
    bad = tmp_path / "bad.py"
    bad.write_text("class E(KeyError):\n    pass\n\n\ndef f(x: int) -> int:\n    return x\n")
    got = [f for f in aotcheck.check(ok).findings if "exc" in f.rule or f.rule in ("aot/exception", "aot/inheritance")]
    assert not got, got
    assert any(f.rule == "aot/exc-base" for f in aotcheck.check(bad).findings)


def test_default_mode_is_unaffected(tmp_path: Path):
    """The default (non-AOT) lowering never sees an exception class: the module is lowered as before."""
    from typedpython import frontend
    from conftest import decorate_compiled
    src = tmp_path / "m.py"
    src.write_text(decorate_compiled(
        "class E(Exception):\n    pass\n\n\ndef f(x: int) -> int:\n    return x + 1\n"))
    m = frontend.lower(src)
    assert [f.name for f in m.functions] == ["f"] and not m.classes


# --- sanitizers and failure injection ---------------------------------------------------------------------------------

@pytest.mark.parametrize("name,arg", [("args_rule", "5"), ("hierarchy", "2"), ("loops_and_leaks", "60"), ("reraise", "1"),
                                      ("deep_frames", "30"), ("basic", "4")])
def test_failure_injection_leaves_no_use_after_free_and_no_leak(tmp_path: Path, name: str, arg: str):
    """Every n-th string allocation fails with MemoryError (`-DTPA_FAIL_AT`, `TPA_FAIL_AT=n`): an exception object built
    by `__init__` that fails is released (the class's own destructor), the program catches it or ends with it. Under
    TP_SANITIZE=1 the sanitizers check every cleanup path (the leak checker runs where the platform has one)."""
    _need_cc()
    src = _write(tmp_path, PROGRAMS[name], f"{name}.py")
    exe = aot.build(src, tmp_path / "inj_bin", defines=("TPA_FAIL_AT",))
    argv = [arg, "0"] if name == "reraise" else [arg]
    ran = 0
    for n in range(0, 240, 2):
        env = _env()
        env["TPA_FAIL_AT"] = str(n)
        got = subprocess.run([str(exe), *argv], capture_output=True, env=env)
        ran += 1
        assert got.returncode in (0, 1), (n, got.returncode, got.stderr[-1500:])
        assert b"AddressSanitizer" not in got.stderr and b"LeakSanitizer" not in got.stderr \
            and b"runtime error" not in got.stderr, (n, got.stderr[-1500:])
        if got.returncode == 1:
            assert _last(got.stderr).split(b":")[0] in (b"MemoryError", b"Down", b"AppError", b"Msg", b"Tick", b"Tock",
                                                          b"Inner", b"Other", b"IntArg", b"Plain", b"Reset", b"Sub",
                                                          b"Late", b"Two", b"Three", b"FloatArg", b"BoolArg", b"Reset2",
                                                          b"Reset0", b"ResetInt", b"CodeError", b"DbError", b"LockError",
                                                          b"AppError"), (n, got.stderr[-500:])
    assert ran > 100


# --- the library -----------------------------------------------------------------------------------------------------

LIBSRC = '''
class AppError(Exception):
    code: int

    def __init__(self, code: int):
        self.code = code


class DeepError(AppError):
    pass


class Quiet(ValueError):
    pass


def check(x: int) -> int:
    if x == 1:
        raise AppError(7)
    if x == 2:
        raise DeepError(8)
    if x == 3:
        raise ValueError("plain")
    if x == 5:
        raise Quiet
    try:
        if x == 4:
            raise AppError(9)
    except AppError as e:
        return e.code
    return x
'''


def test_last_error_names_a_user_class_as_cpython_qualifies_it(tmp_path: Path):
    """In a library the class is `module.Class` (CPython: `__module__` is the module's name, not `__main__`), the text is
    `str(e)`; a built-in class stays bare."""
    from test_aot_lib import Lib, reference
    _need_cc()
    src = tmp_path / "appmod.py"
    src.write_text(LIBSRC, encoding="utf-8")
    files = aot.build_library(src, tmp_path / "out", exports=["check"], prefix="app")
    lib, ref = Lib(files), reference(src, "appmod")
    for x in range(7):
        try:
            want = ("ok", ref.check(x))
        except Exception as e:                                  # noqa: BLE001
            t = type(e)
            want = ("err", t.__name__ if t.__module__ == "builtins" else f"{t.__module__}.{t.__qualname__}", str(e))
        status, outs = lib.raw("check", x)
        got = ("ok", outs[0]) if status == 0 else ("err", *lib.error())
        assert got == want, (x, got, want)
    assert lib.raw("check", 0)[0] == 0 and lib.error() is None


def test_an_exception_class_in_an_exported_signature_is_refused(tmp_path: Path):
    src = tmp_path / "badlib.py"
    src.write_text("class E(Exception):\n    pass\n\n\ndef f(e: E) -> int:\n    return 1\n", encoding="utf-8")
    with pytest.raises(aot.AotError) as raised:
        aot.build_library(src, tmp_path / "out", exports=["f"], prefix="bad")
    assert any(f.rule == "aot/export" or f.rule.startswith("aot/library") for f in raised.value.findings), raised.value.findings


def test_a_user_exception_keeps_its_object_through_a_finally(tmp_path: Path):
    """A user exception that passes a `finally` block (S3c) is raised again with its object (S3d): an outer handler reads its
    fields. Red before the fix: the `finally` path re-raised the class and text only, and `e.code` read a NULL object."""
    _compare(tmp_path, """
        import sys


        class E(Exception):
            code: int

            def __init__(self, code: int) -> None:
                super().__init__("e" + str(code))
                self.code = code


        def f(n: int) -> int:
            try:
                if n > 0:
                    raise E(n)
            finally:
                print("fin", n)
            return n


        def g(n: int) -> int:
            for i in range(3):
                try:
                    try:
                        return f(n + i)
                    finally:
                        print("g fin", i)
                except E as e:
                    print("g caught", e.code)
                    if i == 1:
                        return -1
            return 0


        def main() -> None:
            n = int(sys.argv[1])
            print(g(n))
            try:
                f(n)
            except E as e:
                print("code", e.code, e)
            f(n + 5)


        if __name__ == "__main__":
            main()
    """, [["0"], ["1"]])
