"""TypedPython AOT, tier S step 3e (PR-S3e, #443): `with` on a context manager class of the program (docs/design/typedpython-aot.md
4.3.4 "Design for PR-S3e" and "S3e as built"; agent proposal, not owner-confirmed).

Every program is differential: built with the AOT mode and run beside the reference CPython 3.15t on the same arguments; the
exit status, standard output (bytes) and the last line of standard error are compared (owner decision D4: no traceback lines).
Red before S3e: every program here was refused (`aot/statement` "with" in the build). The refusals each name their rule and line.
"""
from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from test_aot_tier_s1 import _env, _last, _need_cc, _write
from typedpython import aot, aotwith


def _py(src: Path, args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-W", "ignore::SyntaxWarning", str(src), *args], capture_output=True)


def _same(args: list[str], py: subprocess.CompletedProcess, nat: subprocess.CompletedProcess) -> None:
    assert nat.returncode == py.returncode, (args, nat.returncode, py.returncode, nat.stderr[-1500:], py.stderr[-1500:])
    assert nat.stdout == py.stdout, (args, nat.stdout[-2500:], py.stdout[-2500:])
    if py.returncode != 0:
        assert _last(nat.stderr) == _last(py.stderr), (args, nat.stderr[-1500:], py.stderr[-1500:])
    else:
        assert nat.stderr == py.stderr, (args, nat.stderr[-1500:], py.stderr[-1500:])


def _compare(tmp_path: Path, source: str, argv_cases: list[list[str]] | None = None, name: str = "prog.py") -> Path:
    _need_cc()
    src = _write(tmp_path, source, name)
    exe = aot.build(src, tmp_path / (src.stem + "_bin"))
    for args in argv_cases or [[]]:
        _same(args, _py(src, args), subprocess.run([str(exe), *args], capture_output=True, env=_env(), timeout=60))
    return src


def _refused(tmp_path: Path, source: str) -> dict[str, list[int]]:
    src = _write(tmp_path, source)
    with pytest.raises(aot.AotError) as raised:
        aot.generate(src)
    out: dict[str, list[int]] = {}
    for f in raised.value.findings:
        out.setdefault(f.rule, []).append(f.line)
    return out


# A manager that prints what CPython passes to `__exit__` and suppresses when told to.
CM = '''
import sys


class Boom(ValueError):
    pass


class Res:
    __slots__ = ("name", "ret")
    name: str
    ret: bool

    def __init__(self, name: str, ret: bool) -> None:
        self.name = name
        self.ret = ret

    def __enter__(self) -> int:
        print("enter", self.name)
        return len(self.name)

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is None:
            print("exit", self.name, "clean", exc is None, tb is None)
        else:
            print("exit", self.name, issubclass(exc_type, ValueError), issubclass(exc_type, (KeyError, IndexError)),
                  isinstance(exc, LookupError), exc_type is Boom, exc_type is not KeyError, exc is not None,
                  tb is not None, f"[{exc}]", str(exc))
        return self.ret
'''


# --- the protocol ----------------------------------------------------------------------------------------------------

def test_enter_exit_order_and_the_arguments_of_exit(tmp_path: Path):
    _compare(tmp_path, CM + '''

def f(n: int) -> int:
    with Res("f", n % 2 == 0) as k:
        print("body", k)
        if n == 1:
            return 10
        if n == 2:
            raise ValueError("two")
        if n == 3:
            d = {1: 2}
            return d[n]
        if n == 4:
            raise Boom("boom")
        if n == 5:
            xs = [1]
            return xs[n]
        if n == 6:
            return 1 // (n - 6)
        if n == 7:
            raise KeyError("seven")
    return 99


def main() -> None:
    for i in range(9):
        try:
            print(f(i))
        except LookupError as e:
            print("caught", repr(e))


if __name__ == "__main__":
    main()
''')


def test_several_items_and_the_parenthesised_form(tmp_path: Path):
    _compare(tmp_path, CM + '''

class Bad:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n

    def __enter__(self) -> int:
        print("bad enter", self.n)
        if self.n > 0:
            raise ValueError("enter failed")
        return self.n

    def __exit__(self, exc_type, exc, tb) -> None:
        print("bad exit", exc_type is None)


def make(name: str) -> Res:
    print("make", name)
    return Res(name, False)


def main() -> None:
    with Res("a", False) as a, Res("bb", False) as b:
        print("two", a, b)
    with (make("c") as c,
          make("dd") as d,
          Res("eee", False)):
        print("three", c, d)
    try:
        with make("x") as x, Bad(1) as y:
            print("unreached", x, y)
    except ValueError as e:
        print("caught", e)
    with Res("s", True), Bad(0):
        raise KeyError("both")
    print("after")


if __name__ == "__main__":
    main()
''')


def test_suppression_follows_the_result(tmp_path: Path):
    _compare(tmp_path, CM + '''

def g(n: int, ret: bool) -> str:
    with Res("g", ret):
        if n > 0:
            raise ValueError("v" + str(n))
        return "clean"
    return "suppressed"


def main() -> None:
    n = int(sys.argv[1])
    for i in range(2):
        try:
            print(g(n, i == 1))
        except ValueError as e:
            print("propagated", e)


if __name__ == "__main__":
    main()
''', [["0"], ["1"], ["2"]])


def test_exit_returning_none_never_suppresses(tmp_path: Path):
    _compare(tmp_path, '''
import sys


class Quiet:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n

    def __enter__(self) -> "Quiet":
        return self

    def __exit__(self, *args) -> None:
        print("quiet exit", self.n)


def main() -> None:
    n = int(sys.argv[1])
    with Quiet(1) as q:
        print("body", q.n)
    with Quiet(2):
        if n > 0:
            raise RuntimeError("out")
    print("not reached when n > 0")


if __name__ == "__main__":
    main()
''', [["0"], ["1"]])


# --- control flow through a with -------------------------------------------------------------------------------------

def test_break_continue_and_return_call_exit_with_none(tmp_path: Path):
    _compare(tmp_path, CM + '''

def loop(n: int) -> int:
    total = 0
    for i in range(n):
        with Res("i" + str(i), False) as k:
            if i == 1:
                continue
            if i == 3:
                break
            total += k
    return total


def ret_str(n: int) -> str:
    with Res("r", False):
        s = "x" * n
        return s + "!"
    return "suppressed"


def nested(n: int) -> int:
    i = 0
    while True:
        i += 1
        with Res("outer", False):
            with Res("inner", n == 2):
                if i == 2:
                    break
                if n == 2:
                    raise ValueError("inner")
    return i


def main() -> None:
    print(loop(5))
    print(ret_str(3))
    print(nested(1))
    print(nested(2))


if __name__ == "__main__":
    main()
''')


def test_try_finally_inside_and_around(tmp_path: Path):
    _compare(tmp_path, CM + '''

def k(n: int) -> int:
    try:
        with Res("k", n == 1):
            try:
                if n > 0:
                    raise ValueError("v")
            finally:
                print("inner finally")
            print("body end")
    finally:
        print("outer finally")
    return n


def h(n: int) -> int:
    try:
        with Res("h", False):
            return n * 2
    except ValueError:
        return -1
    finally:
        print("h finally")
    return 0


def main() -> None:
    for n in range(3):
        try:
            print(k(n))
        except ValueError as e:
            print("k raised", e)
    print(h(4))


if __name__ == "__main__":
    main()
''')


def test_an_exception_in_exit_replaces_the_pending_one(tmp_path: Path):
    _compare(tmp_path, '''
import sys


class R:
    __slots__ = ("when",)
    when: int

    def __init__(self, when: int) -> None:
        self.when = when

    def __enter__(self) -> "R":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        print("R exit", exc_type is None)
        if self.when == 1 or (self.when == 2 and exc_type is not None):
            raise RuntimeError("from exit")
        return False


def run(n: int, raising: bool) -> None:
    with R(n):
        if raising:
            raise ValueError("inner")
        print("body")


def main() -> None:
    for n in range(3):
        for r in range(2):
            try:
                run(n, r == 1)
            except RuntimeError as e:
                print("runtime", e)
            except ValueError as e:
                print("value", e)
    run(int(sys.argv[1]), True)


if __name__ == "__main__":
    main()
''', [["0"], ["1"], ["2"]])


def test_uncaught_exception_through_a_with(tmp_path: Path):
    _compare(tmp_path, CM + '''

def main() -> None:
    with Res("m", False):
        print("body")
        raise Boom("not handled")


if __name__ == "__main__":
    main()
''')


def test_sys_exit_reaches_exit_and_may_be_suppressed(tmp_path: Path):
    _compare(tmp_path, '''
import sys


class S:
    __slots__ = ("ret",)
    ret: bool

    def __init__(self, ret: bool) -> None:
        self.ret = ret

    def __enter__(self) -> "S":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        print("exit", exc_type is None, exc_type is SystemExit)
        if exc_type is not None:
            print("an Exception:", issubclass(exc_type, Exception), "a BaseException:", issubclass(exc_type, BaseException))
        return self.ret


def main() -> None:
    n = int(sys.argv[1])
    with S(n % 2 == 1):
        if n < 2:
            sys.exit(3)
        sys.exit("message")
    print("after the with")
    try:
        with S(False):
            print("inner")
    finally:
        print("finally")
    sys.exit(n)


if __name__ == "__main__":
    main()
''', [["0"], ["1"], ["2"], ["3"]])


def test_a_target_that_is_not_a_name_is_stored_inside_the_with(tmp_path: Path):
    _compare(tmp_path, '''
class Pair:
    __slots__ = ("a",)
    a: int

    def __init__(self, a: int) -> None:
        self.a = a

    def __enter__(self) -> tuple[int, int]:
        return (self.a, self.a + 1)

    def __exit__(self, exc_type, exc, tb) -> bool:
        print("exit", exc_type is None)
        return False


class Holder:
    __slots__ = ("v",)
    v: int

    def __init__(self) -> None:
        self.v = 0


class One:
    __slots__ = ()

    def __enter__(self) -> int:
        return 7

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def main() -> None:
    with Pair(3) as (x, y):
        print(x, y)
    h = Holder()
    with One() as h.v:
        print("field", h.v)


if __name__ == "__main__":
    main()
''')


def test_a_class_without_the_protocol_raises_cpythons_type_error(tmp_path: Path):
    _compare(tmp_path, '''
import sys


class NoExit:
    __slots__ = ()

    def __enter__(self) -> int:
        return 1


class Plain:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n


def make(n: int) -> Plain:
    print("made", n)
    return Plain(n)


def main() -> None:
    try:
        with NoExit():
            print("unreached")
    except TypeError as e:
        print("caught", e)
    if len(sys.argv) > 1:
        with make(2) as p:
            print("unreached", p.n)


if __name__ == "__main__":
    main()
''', [[], ["x"]])


def test_user_exception_classes_in_exit(tmp_path: Path):
    _compare(tmp_path, '''
import sys


class AppError(Exception):
    pass


class DbError(AppError):
    code: int

    def __init__(self, code: int) -> None:
        super().__init__("db " + str(code))
        self.code = code


class Guard:
    __slots__ = ()

    def __enter__(self) -> "Guard":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is None:
            return False
        print("seen", issubclass(exc_type, AppError), exc_type is DbError, isinstance(exc, (DbError, KeyError)), str(exc))
        return issubclass(exc_type, AppError) and not isinstance(exc, DbError)


def run(n: int) -> str:
    with Guard():
        if n == 1:
            raise AppError("app")
        if n == 2:
            raise DbError(7)
        if n == 3:
            raise KeyError("k")
        return "ok"
    return "swallowed"


def main() -> None:
    for n in range(4):
        try:
            print(run(n))
        except DbError as e:
            print("db", e.code)
        except KeyError as e:
            print("key", e)


if __name__ == "__main__":
    main()
''')


def test_with_in_the_entry_block_and_a_manager_from_a_field_and_a_method(tmp_path: Path):
    _compare(tmp_path, CM + '''

class Pool:
    __slots__ = ("res",)
    res: Res

    def __init__(self) -> None:
        self.res = Res("pool", False)

    def get(self) -> Res:
        return self.res

    def run(self) -> None:
        with self.res as k:
            print("field", k)
        with self.get() as k2:
            print("method", k2)


if __name__ == "__main__":
    p = Pool()
    p.run()
    r: Res = Res("ann", True)
    with r:
        raise ValueError("entry")
    q = p.get()
    with q as k3:
        print("assigned", k3)
''')


def test_with_inside_a_handler_and_a_finally_block(tmp_path: Path):
    _compare(tmp_path, CM + '''

def f(n: int) -> int:
    try:
        try:
            if n > 0:
                raise KeyError("k" + str(n))
            return 0
        except KeyError as e:
            with Res("in-handler", n == 2) as k:
                print("handling", e, k)
                if n >= 2:
                    raise ValueError("again")
            return 1
        finally:
            with Res("in-finally", False):
                print("finally body")
    except ValueError as e2:
        print("outer", e2)
    return 2


def main() -> None:
    for n in range(4):
        print(f(n))


if __name__ == "__main__":
    main()
''')


def test_aot_check_reports_only_what_the_build_refuses(tmp_path: Path):
    from typedpython import aotcheck
    ok = _write(tmp_path, CM + '''

def main() -> None:
    with Res("a", False) as k:
        print(k)


if __name__ == "__main__":
    main()
''', "ok.py")
    rules = {f.rule for f in aotcheck.check(ok, front_end=False).findings if f.kind == "error"}
    assert not {r for r in rules if r.startswith("aot/with")}, rules
    bad = _write(tmp_path, "def main() -> None:\n    x = 5\n    with x:\n        print(1)\n", "bad.py")
    rules = {(f.rule, f.line) for f in aotcheck.check(bad, front_end=False).findings}
    assert ("aot/with", 3) in rules, rules


# --- __del__ (D1) ----------------------------------------------------------------------------------------------------

def test_finalizers_of_the_body_and_of_the_target_run_where_cpython_runs_them(tmp_path: Path):
    _compare(tmp_path, '''
class D:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n

    def __del__(self) -> None:
        print("del", self.n)


class C:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n

    def __enter__(self) -> D:
        print("enter", self.n)
        return D(self.n)

    def __exit__(self, exc_type, exc, tb) -> bool:
        print("exit", self.n, exc_type is None)
        return True


def work(n: int) -> None:
    a = D(100 + n)
    print("work", a.n)
    raise ValueError("w")


def f() -> None:
    with C(1):
        print("body1")
    print("after1")
    with C(2) as d:
        print("body2", d.n)
    print("after2")
    with C(3) as d:
        work(3)
    print("after3", d.n)


def main() -> None:
    f()
    print("end")


if __name__ == "__main__":
    main()
''')


# A manager with a finalizer (it is in DelSet): CPython holds it on the value stack, so its last reference goes right after
# `__exit__` returns, on every way out of the `with` (design 4.3.4, fact 9).
DEL_CM = '''
import sys


class D:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n

    def __del__(self) -> None:
        print("del D", self.n)


class C:
    __slots__ = ("n", "ret")
    n: int
    ret: bool

    def __init__(self, n: int, ret: bool) -> None:
        self.n = n
        self.ret = ret

    def __enter__(self) -> int:
        print("enter", self.n)
        return self.n

    def __exit__(self, exc_type, exc, tb) -> bool:
        print("exit", self.n, exc_type is None)
        return self.ret

    def __del__(self) -> None:
        print("del C", self.n)


def work(n: int) -> None:
    a = D(n)
    print("work", a.n)
    raise ValueError("w")
'''


def test_a_manager_with_a_finalizer_is_released_right_after_exit(tmp_path: Path):
    _compare(tmp_path, DEL_CM + '''

def plain() -> None:
    with C(1, False):
        print("body")
    print("after")


def suppressed() -> None:
    with C(2, True):
        work(2)
    print("after")


def propagated() -> None:
    with C(3, False) as k:
        print("k", k)
        work(3)
    print("not reached")


def returns() -> int:
    with C(4, False) as k:
        return k * 10
    return -1


def loop() -> None:
    for i in range(3):
        with C(10 + i, False):
            if i == 0:
                continue
            if i == 2:
                break
            print("body", i)
        print("after", i)
    print("after the loop")


def nested() -> None:
    with C(20, False), C(21, True):
        work(21)
    print("after nested")


def main() -> None:
    n = int(sys.argv[1])
    plain()
    suppressed()
    try:
        propagated()
    except ValueError:
        print("caught")
    print(returns())
    loop()
    nested()
    if n == 1:
        with C(30, True):
            sys.exit(3)
        print("exit suppressed")
    if n == 2:
        with C(31, False):
            sys.exit(4)
    print("end")


if __name__ == "__main__":
    main()
''', [["0"], ["1"], ["2"]])


def test_a_manager_kept_by_a_name_or_a_frame_lives_on(tmp_path: Path):
    # `__enter__` returning the manager: the `as` name keeps it until the function ends; a manager held by a field or a
    # name lives as long as they do; an exception from `__enter__` or `__exit__` keeps the method's frame, so its `self`,
    # until the handler ends; a class without `__exit__` raises CPython's TypeError and the manager goes as it propagates
    _compare(tmp_path, DEL_CM + '''

class S:
    __slots__ = ("n", "mode")
    n: int
    mode: int

    def __init__(self, n: int, mode: int) -> None:
        self.n = n
        self.mode = mode

    def __enter__(self) -> "S":
        print("enter S", self.n)
        if self.mode == 1:
            raise KeyError("enter")
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        print("exit S", self.n)
        if self.mode == 2:
            raise RuntimeError("exit")
        return False

    def __del__(self) -> None:
        print("del S", self.n)


class NoExit:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n

    def __enter__(self) -> int:
        return self.n

    def __del__(self) -> None:
        print("del NoExit", self.n)


class Box:
    __slots__ = ("c",)
    c: C

    def __init__(self, c: C) -> None:
        self.c = c


def as_self() -> None:
    with S(1, 0) as s:
        print("body", s.n)
    print("after, still bound", s.n)


def kept_by_name() -> None:
    c = C(2, False)
    with c:
        print("body")
    print("after, still bound")


def kept_by_field() -> None:
    b = Box(C(3, False))
    with b.c:
        print("body")
    print("after, still in the box")


def enter_fails() -> None:
    with S(4, 1):
        print("not reached")


def exit_fails() -> None:
    with S(5, 2):
        print("body")


def no_exit() -> None:
    with NoExit(6):
        print("not reached")


def main() -> None:
    as_self()
    print("--")
    kept_by_name()
    print("--")
    kept_by_field()
    print("--")
    try:
        enter_fails()
    except KeyError:
        print("caught KeyError")
    print("--")
    try:
        exit_fails()
    except RuntimeError:
        print("caught RuntimeError")
    print("--")
    try:
        no_exit()
    except TypeError as e:
        print("caught", e)
    print("end")


if __name__ == "__main__":
    main()
''')


def test_a_finalizer_manager_in_the_entry_block_and_a_failing_target(tmp_path: Path):
    _compare(tmp_path, DEL_CM + '''

class Make:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n

    def __enter__(self) -> D:
        return D(self.n)

    def __exit__(self, exc_type, exc, tb) -> bool:
        print("exit Make", self.n, exc_type is None)
        return True

    def __del__(self) -> None:
        print("del Make", self.n)


def store(n: int) -> None:
    xs: list[D] = [D(0)]
    with Make(n) as xs[n]:
        print("stored", len(xs))
    print("after", len(xs))


if __name__ == "__main__":
    store(0)
    print("--")
    store(5)
    print("--")
    with C(40, False) as k:
        print("entry", k)
    print("after the entry with")
    with C(41, True):
        work(41)
    print("end")
''')


# --- managers whose class the front end infers -----------------------------------------------------------------------

def test_a_manager_whose_class_is_inferred(tmp_path: Path):
    from typedpython import aotcheck
    src = _compare(tmp_path, CM + '''

def make(name: str) -> Res:
    return Res(name, False)


def pair() -> tuple[Res, Res]:
    return (Res("p1", False), Res("p2", True))


def main() -> None:
    ms = [Res("a", False), Res("b", True)]
    for m in ms:
        with m as k:
            print("loop", k)
    for i in range(len(ms)):
        with ms[i] as k:
            print("item", i, k)
            if i == 1:
                raise ValueError("item")
    first = ms[0]
    with first:
        print("first")
    built = make("made")
    with built as k:
        print("made", k)
    a, b = pair()
    with a, b:
        raise KeyError("pair")
    with ms[len(ms) - 1]:
        raise IndexError("last")
    print("end")


if __name__ == "__main__":
    main()
''')
    # aot-check reads the same inference as the build (a threaded program's `with lock:` is tier T there, pending)
    rules = {(f.rule, f.line) for f in aotcheck.check(src, front_end=False).findings if f.kind == "error"}
    assert not {r for r in rules if r[0].startswith("aot/with")}, rules


def test_an_inferred_manager_beside_a_lock(tmp_path: Path):
    _compare(tmp_path, '''
import threading


class Tally:
    __slots__ = ("label",)
    label: str

    def __init__(self, label: str) -> None:
        self.label = label

    def __enter__(self) -> str:
        return self.label

    def __exit__(self, exc_type, exc, tb) -> bool:
        print("exit", self.label, exc_type is None)
        return False


lock = threading.Lock()
counts: list[int] = [0]


def work(n: int) -> None:
    for _ in range(n):
        with lock:
            counts[0] += 1


def main() -> None:
    t = threading.Thread(target=work, args=(500,))
    t.start()
    t.join()
    tallies = [Tally("a"), Tally("b")]
    for m in tallies:
        with m as label, lock:
            print(label, counts[0])


if __name__ == "__main__":
    main()
''')


# --- the text of the exception in `__exit__` -------------------------------------------------------------------------

SHOW = '''
import sys


class Boom(ValueError):
    pass


class Pair(Exception):
    def __init__(self, a: int, b: str) -> None:
        super().__init__(a, b)


class Show:
    __slots__ = ("ret",)
    ret: bool

    def __init__(self, ret: bool) -> None:
        self.ret = ret

    def __enter__(self) -> int:
        return 0

    def __exit__(self, exc_type, exc, tb) -> bool:
        print("str", str(exc), f"[{exc}]", repr(exc), type(exc).__name__)
        print(exc)
        if exc_type is not None:
            print("name", exc_type.__name__, exc_type.__qualname__)
        if exc is None:
            return False
        print("qual", exc_type.__qualname__)
        return self.ret
'''


def test_str_and_repr_of_a_system_exit_in_exit(tmp_path: Path):
    _compare(tmp_path, SHOW + '''

def main() -> None:
    n = int(sys.argv[1])
    with Show(n >= 20):
        k = n % 20
        if k == 0:
            sys.exit()
        if k == 1:
            sys.exit(None)
        if k == 2:
            raise SystemExit
        if k == 3:
            raise SystemExit(None)
        if k == 4:
            sys.exit(True)
        if k == 5:
            sys.exit(4294967297)
        if k == 6:
            sys.exit(10 ** 30)
        if k == 7:
            sys.exit("msg 'q'")
        if k == 8:
            raise SystemExit()
        if k == 9:
            sys.exit(-3)
        if k == 10:
            sys.exit(n * 0 + 7)
        if k == 11:
            raise SystemExit(False)
        if k == 12:
            sys.exit("")
    print("after the with")


if __name__ == "__main__":
    main()
''', [[str(i)] for i in range(13)] + [["20"], ["25"], ["27"]])


def test_repr_and_name_of_the_exception_in_exit(tmp_path: Path):
    _compare(tmp_path, SHOW + '''

def main() -> None:
    xs = [1, 2]
    d = {"a": 1}
    for k in range(10):
        with Show(True):
            if k == 1:
                raise ValueError("v")
            if k == 2:
                raise Boom("b")
            if k == 3:
                raise Boom()
            if k == 4:
                raise Pair(1, "x")
            if k == 5:
                raise KeyError("k")
            if k == 6:
                print(xs[k])
            if k == 7:
                print(d["zz"])
            if k == 8:
                print(1 // (k - 8))
            if k == 9:
                raise LookupError
    with Show(False):
        raise Boom("uncaught")


if __name__ == "__main__":
    main()
''')


# --- threads and libraries -------------------------------------------------------------------------------------------

def test_lock_and_a_user_manager_in_one_threaded_program(tmp_path: Path):
    _compare(tmp_path, '''
import threading


class Tally:
    __slots__ = ("label",)
    label: str

    def __init__(self, label: str) -> None:
        self.label = label

    def __enter__(self) -> str:
        return self.label

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


lock = threading.Lock()
counts: list[int] = [0]


def work(n: int) -> None:
    for _ in range(n):
        with lock:
            counts[0] += 1


def main() -> None:
    t1 = threading.Thread(target=work, args=(1000,))
    t2 = threading.Thread(target=work, args=(1000,))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    with Tally("total") as label, lock:
        print(label, counts[0])


if __name__ == "__main__":
    main()
''')


def test_library_export_with_a_manager(tmp_path: Path):
    from test_aot_lib import Lib, reference
    _need_cc()
    src = tmp_path / "cmlib.py"
    src.write_text(textwrap.dedent('''
        class Guard:
            __slots__ = ("n",)
            n: int

            def __init__(self, n: int) -> None:
                self.n = n

            def __enter__(self) -> int:
                return self.n

            def __exit__(self, exc_type, exc, tb) -> bool:
                return isinstance(exc, ZeroDivisionError)


        def check(x: int) -> int:
            with Guard(x) as k:
                return 100 // (k - 3)
            return -1
    ''').lstrip(), encoding="utf-8")
    files = aot.build_library(src, tmp_path / "out", exports=["check"], prefix="cm")
    lib, ref = Lib(files), reference(src, "cmlib")
    for x in range(6):
        status, outs = lib.raw("check", x)
        assert status == 0 and outs[0] == ref.check(x), (x, status, outs)


# --- the generated C of programs without a user manager --------------------------------------------------------------

@pytest.mark.parametrize("source", [
    "import threading\n\nlock = threading.Lock()\nn: list[int] = [0]\n\n\ndef main() -> None:\n    with lock:\n        n[0] += 1\n"
    "    with lock as got:\n        print(got, n[0])\n\n\nif __name__ == \"__main__\":\n    main()\n",
    "def main() -> None:\n    try:\n        print(1 // 0)\n    finally:\n        print(2)\n\n\nif __name__ == \"__main__\":\n    main()\n",
])
def test_a_program_without_a_user_manager_generates_the_c_it_did_before(tmp_path: Path, source: str, monkeypatch):
    src = _write(tmp_path, source)
    now = aot.generate(src)
    monkeypatch.setattr(aotwith, "desugar", lambda tree: [])
    monkeypatch.setattr(aotwith, "finish", lambda tree: None)
    assert aot.generate(src) == now


# --- refusals --------------------------------------------------------------------------------------------------------

EXIT_HEAD = '''
class M:
    __slots__ = ()

    def __enter__(self) -> int:
        return 1

'''

EXIT_TAIL = '''

def main() -> None:
    with M():
        print(1)


if __name__ == "__main__":
    main()
'''


@pytest.mark.parametrize("exit_def, line", [
    ("    def __exit__(self, exc_type, exc, tb) -> bool:\n        print(exc.args)\n        return False\n", 8),
    ("    def __exit__(self, exc_type, exc, tb) -> bool:\n        print(exc_type.__name__)\n        return False\n", 8),
    ("    def __exit__(self, exc_type, exc, tb) -> bool:\n        if exc is None:\n            print(exc_type.__qualname__)\n"
     "        return False\n", 9),
    ("    def __exit__(self, exc_type, exc, tb) -> bool:\n        print(exc_type.__doc__ if exc_type is not None else 1)\n"
     "        return False\n", 8),
    ("    def __exit__(self, exc_type, exc, tb) -> bool:\n        x = exc\n        return False\n", 8),
    ("    def __exit__(self, exc_type, exc, tb) -> bool:\n        return isinstance(exc, OSError)\n", 8),
    ("    def __exit__(self, exc_type, exc, tb) -> bool:\n        return issubclass(exc, ValueError)\n", 8),
    ("    def __exit__(self, exc_type, exc, tb) -> int:\n        return 0\n", 7),
    ("    def __exit__(self, exc_type, exc) -> bool:\n        return False\n", 7),
])
def test_exit_rules_are_refused_with_their_line(tmp_path: Path, exit_def: str, line: int):
    got = _refused(tmp_path, EXIT_HEAD + exit_def + EXIT_TAIL)
    assert line in got.get("aot/with-exit", []), got


def test_direct_calls_of_the_protocol_methods_are_refused(tmp_path: Path):
    got = _refused(tmp_path, EXIT_HEAD + "    def __exit__(self, exc_type, exc, tb) -> bool:\n        return False\n" + '''

def main() -> None:
    m = M()
    print(m.__enter__())


if __name__ == "__main__":
    main()
''')
    assert 13 in got.get("aot/with-exit", []), got


def test_enter_with_a_parameter_is_refused(tmp_path: Path):
    got = _refused(tmp_path, '''
class M:
    __slots__ = ()

    def __enter__(self, n: int) -> int:
        return n

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False
''' + EXIT_TAIL)
    assert 4 in got.get("aot/with-exit", []), got


@pytest.mark.parametrize("body", [
    "    x = 5\n    with x:\n        print(1)\n",
    "    xs: list[int] = [1]\n    with xs:\n        print(1)\n",
    "    with open('f') as fh:\n        print(1)\n",
])
def test_a_context_expression_that_is_not_a_known_manager_is_refused(tmp_path: Path, body: str):
    got = _refused(tmp_path, "def main() -> None:\n" + body + "\n\nif __name__ == \"__main__\":\n    main()\n")
    assert 3 in got.get("aot/with", []) or 2 in got.get("aot/with", []), got


def test_contextlib_is_refused(tmp_path: Path):
    got = _refused(tmp_path, '''
from contextlib import contextmanager


def main() -> None:
    print(1)


if __name__ == "__main__":
    main()
''')
    assert 1 in got.get("aot/with-contextlib", []), got


def test_async_with_stays_refused(tmp_path: Path):
    got = _refused(tmp_path, EXIT_HEAD + "    def __exit__(self, exc_type, exc, tb) -> bool:\n        return False\n" + '''

async def g() -> None:
    async with M():
        print(1)


def main() -> None:
    print(1)


if __name__ == "__main__":
    main()
''')
    assert got, got
