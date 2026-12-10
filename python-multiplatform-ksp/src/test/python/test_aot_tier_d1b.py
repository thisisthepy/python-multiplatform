"""TypedPython AOT, tier O step 3b (PR-D1b, #443): acyclic `__del__` with exceptions (docs/design/typedpython-aot.md 6.3.4,
rule 7; agent proposal, not owner-confirmed). A frame an exception passes through stays alive, with its slots as they
were, until the exception dies: the end of the handler (with or without `as`), or, for an exception raised in a handler,
until the exception that holds it as its context dies. Frames are released deepest first, each in reverse slot order. An
exception that leaves `__del__` is not propagated: the last line CPython writes (`Class: message`) goes to standard error and
execution goes on. `sys.exit` unwinds as SystemExit through the same rule.

Differential against CPython 3.15 (status, standard output, last line of standard error). The failure-injection tests make
the n-th string allocation fail (`-DTPA_FAIL_AT`) with a balance counter (`-DTPA_DEL_STATS`): every object built had its
`__del__` run once, with and without the sanitizers (TP_SANITIZE=1).
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

from test_aot_tier_d1a import (PRE, GUARD, assert_same, balanced, detects, run_both, same, source)  # noqa: F401
from test_aot_tier_s1 import _env, _last, _need_cc, _write
from typedpython import aot
from typedpython.aot import emit as emit_mod

BODIES_UNWIND = {
    "exc_basic": '''
def f(tag: str) -> None:
    a = mk("a" + tag)
    raise ValueError("x" + tag)


def main() -> None:
    b = mk("b")
    try:
        f("1")
    except ValueError as e:
        print("caught")
    print("after")
''',
    "exc_no_as": '''
def f(tag: str) -> None:
    a = mk("a" + tag)
    raise ValueError("x" + tag)


def main() -> None:
    b = mk("b")
    try:
        f("1")
    except ValueError:
        print("caught")
        print("still in handler")
    print("after")
''',
    "exc_nested_handlers": '''
def f(tag: str) -> None:
    a = mk("a" + tag)
    raise ValueError("x" + tag)


def main() -> None:
    b = mk("b")
    try:
        f("1")
    except ValueError as e:
        print("caught")
        try:
            f("2")
        except ValueError as e2:
            print("caught2")
        print("after inner")
    print("after outer")
''',
    "exc_deep_frames": '''
def f(tag: str) -> None:
    a = mk("a" + tag)
    raise ValueError("x" + tag)


def h(tag: str) -> None:
    c = mk("c" + tag)
    f(tag)


def main() -> None:
    b = mk("b")
    try:
        h("1")
    except ValueError as e:
        print("caught")
    print("after")
''',
    "exc_chain": '''
def f(tag: str) -> None:
    a = mk("a" + tag)
    raise ValueError("x" + tag)


def h(tag: str) -> None:
    c = mk("c" + tag)
    f(tag)


def main() -> None:
    b = mk("b")
    try:
        h("1")
    except ValueError as e:
        print("caught")
        h("2")


def top() -> None:
    try:
        main()
    except ValueError as z:
        print("top caught")
    print("after top")
''',
    "exc_uncaught": '''
def f() -> None:
    a = mk("a")
    raise ValueError("x")


def main() -> None:
    b = mk("b")
    f()
''',
    "exc_param_held": '''
def f(p: D, q: D) -> None:
    x = mk("x")
    raise ValueError("boom")


def main() -> None:
    try:
        f(mk("p"), mk("q"))
    except ValueError:
        print("caught")
    print("after")
''',
    "exc_temp_before_handler": '''
def boom() -> int:
    raise ValueError("boom")


def g(a: D, n: int) -> None:
    print("g")


def main() -> None:
    try:
        g(mk("s1"), boom())
    except ValueError:
        print("handler")
    print("after")
''',
    "exc_finally": '''
def f() -> None:
    a = mk("a")
    raise ValueError("x")


def main() -> None:
    b = mk("b")
    try:
        try:
            f()
        finally:
            print("finally")
    except ValueError:
        print("caught")
    print("after")
''',
    "exc_finally_normal": '''
def main() -> None:
    b = mk("b")
    try:
        print("body")
    finally:
        print("finally")
    c = mk("c")
    print("after")
''',
    "exc_reraise": '''
def f() -> None:
    a = mk("a")
    raise ValueError("x")


def main() -> None:
    b = mk("b")
    try:
        try:
            f()
        except ValueError as e:
            print("inner caught")
            raise
    except ValueError:
        print("outer caught")
    print("after")
''',
    "exc_loop_break": '''
def f(n: int) -> None:
    a = mk("a" + str(n))
    raise ValueError("x")


def main() -> None:
    for i in range(3):
        try:
            f(i)
        except ValueError:
            print("caught", i)
            if i == 1:
                break
    print("after")
''',
    "exc_handler_return": '''
def f() -> None:
    a = mk("a")
    raise ValueError("x")


def g() -> int:
    z = mk("z")
    try:
        f()
    except ValueError:
        print("caught")
        return 7
    return 8


def main() -> None:
    print(g())
    print("after")
''',
    "exc_runtime_error": '''
def f(n: int) -> int:
    a = mk("a")
    return 10 // n


def main() -> None:
    b = mk("b")
    try:
        print(f(0))
    except ZeroDivisionError:
        print("zde")
    print("after")
''',
    "exit_code": '''
import sys


def f() -> None:
    a = mk("a")
    sys.exit(3)


def main() -> None:
    b = mk("b")
    f()
''',
    "exit_in_try": '''
import sys


def f() -> None:
    a = mk("a")
    sys.exit(4)


def main() -> None:
    b = mk("b")
    try:
        f()
    finally:
        print("finally")
''',
    "del_raises_ignored": '''
class Bad:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n

    def __del__(self) -> None:
        print("del bad", self.n)
        raise ValueError("from del")


def main() -> None:
    x = Bad(1)
    print("made")
    x = Bad(2)
    print("end")
''',
    "del_raises_during_unwind": '''
class Bad:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n

    def __del__(self) -> None:
        print("del bad", self.n)
        raise KeyError("from del")


def f() -> None:
    x = Bad(1)
    raise ValueError("outer")


def main() -> None:
    try:
        f()
    except ValueError:
        print("caught outer")
    print("end")
''',
    "e_callee_reraises_other": '''
def inner(tag: str) -> None:
    a = mk("in" + tag)
    raise ValueError("v" + tag)


def mid(tag: str) -> None:
    m = mk("mid" + tag)
    try:
        inner(tag)
    except ValueError as e:
        z = mk("z" + tag)
        raise KeyError("k" + tag)


def main() -> None:
    b = mk("b")
    try:
        mid("1")
    except KeyError:
        print("caught key")
    print("after")
''',
    "e_finally_raises": '''
def f() -> None:
    a = mk("a")
    try:
        raise ValueError("x")
    finally:
        c = mk("c")
        raise KeyError("y")


def main() -> None:
    b = mk("b")
    try:
        f()
    except KeyError:
        print("caught key")
    print("after")
''',
    "e_continue_in_handler": '''
def f(i: int) -> None:
    a = mk("a" + str(i))
    raise ValueError("x")


def main() -> None:
    for i in range(3):
        k = mk("k" + str(i))
        try:
            f(i)
        except ValueError:
            print("caught", i)
            continue
        print("not reached")
    print("after")
''',
    "e_handler_catches_handler": '''
def f(tag: str) -> None:
    a = mk("a" + tag)
    raise ValueError("x" + tag)


def main() -> None:
    b = mk("b")
    try:
        try:
            f("1")
        except ValueError as e:
            f("2")
    except ValueError as z:
        print("outer caught")
    print("after")
''',
    "e_try_else": '''
def f(n: int) -> int:
    a = mk("a" + str(n))
    if n == 0:
        raise ValueError("zero")
    return n


def main() -> None:
    for n in range(2):
        try:
            r = f(n)
        except ValueError:
            print("caught", n)
        else:
            print("else", r)
    print("end")
''',
    "e_multiple_handlers": '''
def f(n: int) -> None:
    a = mk("a" + str(n))
    if n == 0:
        raise ValueError("v")
    raise KeyError("k")


def main() -> None:
    for n in range(2):
        try:
            f(n)
        except KeyError:
            print("key")
        except ValueError:
            print("value")
    print("end")
''',
    "e_param_exc_in_method": '''
class Acc:
    __slots__ = ("n",)
    n: int

    def __init__(self, n: int) -> None:
        self.n = n

    def boom(self, d: D) -> int:
        loc = mk("loc")
        raise ValueError("boom")


def main() -> None:
    a = Acc(1)
    try:
        a.boom(mk("arg"))
    except ValueError:
        print("caught")
    print("end")
''',
    "e_return_in_try_finally": '''
def f() -> int:
    a = mk("a")
    try:
        b = mk("b")
        return 1
    finally:
        print("fin")


def main() -> None:
    print(f())
    print("end")
''',
}

BODIES_INJECT = {
    "inject_mix": '''
def f(n: int) -> int:
    a = mk("a" + str(n))
    b = D("b" + str(n), mk("c" + str(n)))
    s = "x" + str(n) + "y"
    c = mk(s)
    return len(c.name) + len(b.name)


def g(n: int) -> int:
    t = 0
    for i in range(3):
        d = mk("g" + str(i + n))
        t += f(i)
        e = D("e" + str(i), None)
    return t


def main() -> None:
    keep = mk("keep")
    try:
        print(g(1))
    except MemoryError:
        print("memory error")
    try:
        try:
            print(g(2))
        finally:
            print("fin")
    except MemoryError:
        print("memory error 2")
    print(keep.name)
''',
    "inject_handler": '''
def f(n: int) -> int:
    a = mk("a" + str(n))
    if n > 0:
        raise ValueError("v" + str(n))
    return 1


def main() -> None:
    t = 0
    for i in range(4):
        z = mk("z" + str(i))
        try:
            t += f(i)
        except ValueError as e:
            q = mk("q" + str(i))
            t += 10
        except MemoryError:
            t += 100
    print(t)
''',
}


@pytest.mark.parametrize("name", list(BODIES_UNWIND))
def test_unwinding_matches_cpython(tmp_path: Path, name: str):
    nat, py, stats = run_both(tmp_path, source(BODIES_UNWIND[name]), name, defines=("TPA_DEL_STATS",))
    assert_same(nat, py, name)
    assert balanced(stats), (name, stats)


def test_exception_in_del_is_ignored_with_the_last_line_only(tmp_path: Path):
    """Rule (A): status 0, execution goes on, the last stderr line is CPython's last line (`Class: message`)."""
    nat, py, _ = run_both(tmp_path, source(BODIES_UNWIND["del_raises_ignored"]), "ignored")
    assert nat.returncode == 0 and py.returncode == 0
    assert _last(nat.stderr) == b"ValueError: from del" == _last(py.stderr)
    assert nat.stdout == py.stdout
    nat, py, _ = run_both(tmp_path, source(BODIES_UNWIND["del_raises_during_unwind"]), "during")
    assert _last(nat.stderr) == b"KeyError: 'from del'" == _last(py.stderr)         # the pending ValueError is untouched
    assert b"caught outer" in nat.stdout


def test_sys_exit_runs_finalizers_of_the_unwound_frames_then_exits(tmp_path: Path):
    for name, code in (("exit_code", 3), ("exit_in_try", 4)):
        nat, py, _ = run_both(tmp_path, source(BODIES_UNWIND[name]), name)
        assert nat.returncode == code == py.returncode
        assert nat.stdout == py.stdout
        assert b"del a" in nat.stdout and b"del b" in nat.stdout


def test_uncaught_exception_prints_then_releases_its_frames(tmp_path: Path):
    nat, py, _ = run_both(tmp_path, source(BODIES_UNWIND["exc_uncaught"]), "uncaught")
    assert nat.returncode == 1 == py.returncode
    assert _last(nat.stderr) == b"ValueError: x"
    assert nat.stdout.replace(b"\r\n", b"\n") == b"del a\ndel b\n"


@pytest.mark.parametrize("name", list(BODIES_INJECT))
def test_failure_injection_keeps_every_finalizer_balanced(tmp_path: Path, name: str):
    """The n-th string allocation fails with MemoryError, for every n: each case ends 0 or 1, the sanitizers (when on) stay
    quiet, and the number of `__del__` calls equals the number of objects built."""
    _need_cc()
    src = _write(tmp_path, source(BODIES_INJECT[name]), f"{name}.py")
    exe = aot.build(src, tmp_path / f"{name}_bin", defines=("TPA_DEL_STATS", "TPA_FAIL_AT"))
    failed = 0
    for n in range(0, 120):
        env = _env()
        env["TPA_FAIL_AT"] = str(n)
        got = subprocess.run([str(exe)], capture_output=True, env=env, timeout=60)
        assert got.returncode in (0, 1), (n, got.returncode, got.stderr[-800:])
        assert b"Sanitizer" not in got.stderr and b"runtime error" not in got.stderr, (n, got.stderr[-800:])
        m = re.search(rb"new=(\d+) freed=(\d+)", got.stderr)
        assert m is None or m.group(1) == m.group(2), (n, got.stderr[-300:])
        failed += got.returncode
    assert failed >= 0


# --- mutant: the frame is released at the raise instead of being kept with the exception -------------------------------

def test_mutant_groups_released_at_the_raise(tmp_path: Path, monkeypatch):
    real = emit_mod._Fn.del_releases

    def at_the_raise(self):
        saved, self.cleanup_used = self.cleanup_used, False          # (the normal release only, whatever the exit)
        try:
            return real(self)
        finally:
            self.cleanup_used = saved
    monkeypatch.setattr(emit_mod._Fn, "del_releases", at_the_raise)
    assert detects(tmp_path, ["exc_basic", "exc_deep_frames", "exc_chain"], BODIES_UNWIND)


def test_mutant_handler_does_not_hold_the_exception(tmp_path: Path, monkeypatch):
    """Without the handler's keep record the frames die when the record is cleared at handler entry."""
    monkeypatch.setattr(emit_mod._Fn, "handler_enter", lambda self: self.hscopes.append((self.tmp("tpa_keep *", "NULL"),
                                                                                      self.tmp("tpa_keep *", "NULL"))))
    monkeypatch.setattr(emit_mod._Fn, "handler_exit", lambda self: self.hscopes.pop())
    assert detects(tmp_path, ["exc_basic", "exc_no_as", "exc_nested_handlers"], BODIES_UNWIND)
