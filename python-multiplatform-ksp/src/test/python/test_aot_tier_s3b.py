"""TypedPython AOT, tier S step 3b (PR-S3b, #443): `try` / `except` / `else`, `except C`, `except (A, B)`, `except C as e`,
hierarchy matching, a bare `raise`, `raise e`, `raise X from Y`, and the text of a caught exception
(docs/design/typedpython-aot.md 4.3.3 "S3b as built"; agent proposal, not owner-confirmed). `finally` is S3c.

Every program is differential: built with the AOT mode and run beside the reference CPython on the same arguments; the
exit status, standard output (bytes) and the last line of standard error are compared (owner decision D4: no traceback
lines). Red before S3b: every program with a `try` was refused (`aot/statement`).
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from conftest import decorate_compiled
from test_aot_tier_s1 import _compare, _env, _last, _need_cc, _write
from typedpython import aot, aotexc

# --- every runtime error of S1 to S2c, caught ------------------------------------------------------------------------

# (statement that fails; the function has `n` = 5, `s` = "abc" and the helpers below). Each is one `case<k>` function.
RUNTIME_ERRORS = [
    "return 10 // (n - 5)",
    "return 10 % (n - 5)",
    "return int(n / (n - 5))",
    "x = 1.5 / float(n - 5)\n    return int(x)",
    "xs = [1, 2, 3]\n    return xs[n]",
    "xs = [1, 2, 3]\n    xs[n] = 4\n    return 0",
    "ys: list[int] = []\n    return ys.pop()",
    "xs = [1, 2, 3]\n    return xs.pop(n)",
    "return ord(s[n])",
    "d = {\"a\": 1}\n    return d[s]",
    "d = {1: 2}\n    return d[n]",
    "d: dict[str, int] = {}\n    k, v = d.popitem()\n    return v",
    "d = {\"it's\": 1}\n    return d[\"a'b\"]",
    "return int(s)",
    "return int(\"\")",
    "return int(\" 1 2\")",
    "return int(float(s))",
    "return ord(chr(n - 10))",
    "xs = [1, 2, 3]\n    return xs.index(99)",
    "xs = [1, 2, 3]\n    xs.remove(99)\n    return 0",
    "return len(s.split(\"\"))",
    "return len(s[::n - 5])",
    "return 1 << (n - 10)",
    "return int(math.sqrt(n - 10))",
    "return min([i for i in range(n - 5)])",
    "return max([i for i in range(n - 5)])",
    "return int(float(n ** 500))",
    "return int(math.exp(float(n * 1000)))",
    "return ord(\"ab\")",
    "d = {\"a\": 1, \"b\": 2}\n    for k in d:\n        d[k + \"x\"] = 1\n    return 0",
    "print(\"x\" + chr(0xD800))\n    return 0",
    "print(\"before\" + chr(0xDC80) + chr(0xD800) + chr(0xD801))\n    return 0",
    "b = (\"y\" + chr(0xD800)).encode()\n    return len(b)",
    "b = bytes([255, 65])\n    return len(b.decode())",
    "b = bytes([65, 66, 0xE4, 0xBD])\n    return len(b.decode())",
    "b = bytes([1, 2])\n    return b[n]",
    "assert n < 3, \"n=\" + str(n)\n    return 0",
    "assert n < 3\n    return 0",
    "assert False, 7\n    return 0",
    "raise ValueError",
    "raise ValueError()",
    "raise ValueError(\"\")",
    "raise ValueError(\"msg\\nline2\")",
    "raise KeyError(\"k\")",
    "raise KeyError(5)",
    "raise KeyError()",
    "raise KeyError(\"\")",
    "raise IndexError(s + \"!\")",
    "raise ZeroDivisionError(\"zd\")",
    "raise OverflowError(\"big\")",
    "raise TypeError(f\"bad {n} {s}\")",
    "raise RuntimeError(\"r\")",
    "raise AssertionError(\"a\")",
    "raise AssertionError",
    "raise Exception(\"plain\")",
    "raise LookupError(\"look\")",
    "raise ArithmeticError(\"arith\")",
    "raise UnicodeError(\"uni\")",
    "raise MemoryError()",
    "raise ValueError(\"d\\u00e9j\\u00e0 \\U0001F600\")",
    "raise ValueError(\"a'b\\\"c\")",
    "return 7",
]


def _corpus() -> tuple[str, int]:
    lines = ["import math", "import sys", "", ""]
    for i, body in enumerate(RUNTIME_ERRORS):
        lines += [f"def case{i}(n: int, s: str) -> int:", f"    {body}", ""]
    lines += ["def run(k: int, n: int, s: str) -> int:"]
    for i in range(len(RUNTIME_ERRORS)):
        lines += [f"    if k == {i}:", f"        return case{i}(n, s)"]
    lines += ["    return -1", "", ""]
    lines += [
        "def main() -> None:",
        "    k = int(sys.argv[1])",
        "    try:",
        "        print(\"result\", run(k, 5, \"abc\"))",
        "    except Exception as e:",
        "        print(\"caught\", k, type(e).__name__, \"|\", str(e), \"|\", f\"{e}\", \"|\", repr(e), \"|\", f\"{e!r}\")",
        "        print(e)",
        "    print(\"after\")",
        "", "",
        "if __name__ == \"__main__\":",
        "    main()", ""]
    return "\n".join(lines), len(RUNTIME_ERRORS)


def test_every_runtime_error_is_caught_with_cpythons_text(tmp_path: Path):
    """`str(e)`, `repr(e)`, `f"{e}"`, `f"{e!r}"`, `print(e)`, `type(e).__name__` of every error the S1 to S2c runtime raises
    and of every `raise` form, caught by `except Exception as e`: the text is CPython's, repr included (the five-argument
    repr of the two Unicode errors too)."""
    src, n = _corpus()
    _compare(tmp_path, src, [[str(k)] for k in range(n)])


def test_the_same_errors_by_the_exact_class_and_by_its_base(tmp_path: Path):
    """The class of each error, found by a chain of `except C` clauses of the table, first match wins."""
    src, n = _corpus()
    main_at = src.index("def main()")
    body = src[:main_at] + textwrap.dedent("""
        def main() -> None:
            k = int(sys.argv[1])
            try:
                print("result", run(k, 5, "abc"))
            except ZeroDivisionError as e:
                print("ZeroDivisionError", e)
            except OverflowError as e:
                print("OverflowError", e)
            except ArithmeticError:
                print("ArithmeticError")
            except IndexError as e:
                print("IndexError", e)
            except KeyError as e:
                print("KeyError", e, repr(e))
            except LookupError:
                print("LookupError")
            except UnicodeEncodeError as e:
                print("UnicodeEncodeError", e, repr(e))
            except (UnicodeDecodeError, TypeError) as e:
                print("UnicodeDecodeError or TypeError", type(e).__name__, e)
            except UnicodeError:
                print("UnicodeError")
            except ValueError as e:
                print("ValueError", e)
            except RuntimeError as e:
                print("RuntimeError", e)
            except AssertionError as e:
                print("AssertionError", e)
            except Exception as e:
                print("Exception", type(e).__name__, e)
            print("after")


        if __name__ == "__main__":
            main()
        """)
    _compare(tmp_path, body, [[str(k)] for k in range(n)])


def test_a_base_class_catches_its_runtime_subclasses(tmp_path: Path):
    src, n = _corpus()
    main_at = src.index("def main()")
    for name, cls in (("lookup", "LookupError"), ("arith", "ArithmeticError"), ("value", "ValueError"),
                      ("exc", "Exception"), ("tup", "(ZeroDivisionError, KeyError, IndexError)")):
        body = src[:main_at] + textwrap.dedent(f"""
            def main() -> None:
                k = int(sys.argv[1])
                try:
                    print("result", run(k, 5, "abc"))
                except {cls}:
                    print("caught", k)
                print("after")


            if __name__ == "__main__":
                main()
            """)
        # (an error the clause does not name ends the program: status, stdout and the last stderr line are compared)
        (tmp_path / name).mkdir()
        _compare(tmp_path / name, body, [[str(k)] for k in range(n)])


# --- control flow ----------------------------------------------------------------------------------------------------

def test_try_in_loops_with_break_continue_return(tmp_path: Path):
    _compare(tmp_path, """
import sys


def parse(s: str) -> int:
    try:
        return int(s)
    except ValueError:
        return -1


def first_bad(xs: list[str]) -> int:
    i = -1
    for i in range(len(xs)):
        try:
            v = int(xs[i])
            if v < 0:
                break
        except ValueError:
            continue
        print("ok", i, v)
    return i


def sums(xs: list[str]) -> int:
    total = 0
    i = 0
    while True:
        try:
            if i >= len(xs):
                break
            total += int(xs[i])
        except ValueError as e:
            print("skip", i, e)
        else:
            print("added", i, total)
        i += 1
    return total


def find(xs: list[int], key: int) -> int:
    for x in xs:
        try:
            if 100 // (x - key) > 3:
                return x
        except ZeroDivisionError:
            return -x
    return 0


def ret_from_else(n: int) -> int:
    try:
        v = 10 // n
    except ZeroDivisionError:
        v = 0
    else:
        return v + 1000
    return v


def main() -> None:
    print(parse("12"), parse("x"))
    a = ["1", "x", "-5", "7"]
    print(first_bad(a))
    b = ["1", "a", "3", "b", "5"]
    print(sums(b))
    c = [1, 2, 3, 4]
    d = [1, 2, 5]
    e = [9, 9]
    print(find(c, 3), find(d, 9), find(e, 9))
    print(ret_from_else(0), ret_from_else(5))
    k = int(sys.argv[1])
    g = [str(i) for i in range(k)]
    print(first_bad(g))


if __name__ == "__main__":
    main()
""", [["0"], ["1"], ["3"]])


def test_nested_try_reraise_and_raise_inside_handler(tmp_path: Path):
    _compare(tmp_path, """
import sys


def inner(n: int) -> int:
    try:
        if n == 0:
            raise ValueError("zero")
        if n == 1:
            return 1 // (n - 1)
        if n == 2:
            raise KeyError("two")
        return n
    except ValueError as e:
        print("inner ValueError", e)
        raise
    except ZeroDivisionError:
        print("inner ZeroDivisionError")
        raise OverflowError("converted")
    return -1


def middle(n: int) -> int:
    try:
        try:
            return inner(n)
        except LookupError as e:
            print("middle lookup", e)
            return -2
    except OverflowError as e:
        print("middle overflow", e, repr(e))
        raise RuntimeError("from middle: " + str(e)) from e
    except ValueError as e:
        print("middle value", repr(e))
        raise e


def outer(n: int) -> int:
    try:
        return middle(n)
    except RuntimeError as e:
        print("outer", e)
        return -3
    except Exception as e:
        print("outer exception", type(e).__name__, e)
        raise


def main() -> None:
    k = int(sys.argv[1])
    for i in range(k):
        print("->", outer(i))
    print("done", outer(k))


if __name__ == "__main__":
    main()
""", [["0"], ["1"], ["2"], ["3"], ["4"]])


def test_exception_crosses_calls_and_the_name_is_unbound_after_the_handler(tmp_path: Path):
    _compare(tmp_path, """
import sys


def deep(n: int, s: str) -> str:
    t = s + str(n)
    u = t + "!"
    if n == 0:
        raise ValueError("deep " + u)
    return deep(n - 1, u)


def safe(n: int) -> str:
    try:
        return deep(n, "x")
    except ValueError as e:
        msg = str(e)
    return "caught " + msg


def twice(n: int) -> int:
    a = 0
    try:
        a += 1
        raise IndexError("a" + str(n))
    except IndexError as e:
        a += len(str(e))
    try:
        a += 10
        raise IndexError("b" + str(n))
    except IndexError as e:
        a += len(str(e))
    return a


def main() -> None:
    print(safe(int(sys.argv[1])))
    print(twice(7))


if __name__ == "__main__":
    main()
""", [["0"], ["3"], ["40"]])


def test_else_runs_without_the_handlers_coverage(tmp_path: Path):
    _compare(tmp_path, """
import sys


def f(n: int) -> int:
    log = ""
    try:
        log += "t"
        x = 10 // n
    except ZeroDivisionError:
        log += "z"
    else:
        log += "e"
        y = x // (n - 1)
        log += str(y)
    print(log)
    return len(log)


def main() -> None:
    print(f(int(sys.argv[1])))


if __name__ == "__main__":
    main()
""", [["0"], ["2"], ["1"]])


def test_handler_that_does_not_match_lets_the_error_out(tmp_path: Path):
    _compare(tmp_path, """
import sys


def f(n: int) -> int:
    try:
        return 5 // n
    except KeyError:
        return -1
    except IndexError as e:
        print(e)
        return -2


def main() -> None:
    print("start")
    print(f(int(sys.argv[1])))
    print("end")


if __name__ == "__main__":
    main()
""", [["1"], ["0"]])


def test_a_raise_inside_a_handler_replaces_the_exception(tmp_path: Path):
    _compare(tmp_path, """
import sys


def f(n: int) -> int:
    try:
        return 5 // n
    except ZeroDivisionError as e:
        raise ValueError("second: " + str(e))


def main() -> None:
    print(f(int(sys.argv[1])))


if __name__ == "__main__":
    main()
""", [["1"], ["0"]])


def test_exception_names_and_attribute_forms(tmp_path: Path):
    _compare(tmp_path, """
import sys


def kind(n: int) -> str:
    try:
        if n == 0:
            raise KeyError("a")
        if n == 1:
            raise IndexError("b")
        if n == 2:
            return str(1 // (n - 2))
        raise ValueError("c")
    except Exception as e:
        out = type(e).__name__ + ":" + str(e)
        if isinstance(e, LookupError):
            out += " lookup"
        if isinstance(e, (ZeroDivisionError, ValueError)):
            out += " zv"
        if isinstance(e, KeyError):
            out += " key"
        if isinstance(e, Exception):
            out += " exc"
        return out


def main() -> None:
    for i in range(4):
        print(kind(i))


if __name__ == "__main__":
    main()
""", [[]])


def test_raise_from_evaluates_the_cause(tmp_path: Path):
    _compare(tmp_path, """
import sys


def noisy(s: str) -> str:
    print("noisy", s)
    return s


def f(n: int) -> int:
    try:
        raise ValueError(noisy("first")) from KeyError(noisy("cause"))
    except ValueError as e:
        print(e)
    try:
        raise IndexError("x") from None
    except IndexError as e:
        print(repr(e))
    try:
        y = 1 // n
        print(y)
    except ZeroDivisionError as z:
        try:
            raise RuntimeError("wrapped") from z
        except RuntimeError as r:
            print(r)
    return n


def main() -> None:
    print(f(int(sys.argv[1])))


if __name__ == "__main__":
    main()
""", [["0"], ["1"]])


def test_handlers_with_classes_objects_and_lists(tmp_path: Path):
    _compare(tmp_path, """
import sys


class Box:
    v: int

    def __init__(self, v: int) -> None:
        self.v = v


def pick(xs: list[Box], i: int) -> int:
    b = Box(i * 2)
    try:
        c = xs[i]
        return c.v + b.v
    except IndexError:
        return -b.v


def build(n: int) -> list[str]:
    out: list[str] = []
    for i in range(n):
        try:
            out.append(str(100 // (i - 2)) + "|" + str(n))
        except ZeroDivisionError as e:
            out.append("zde " + str(e))
    return out


def main() -> None:
    xs = [Box(1), Box(2)]
    print(pick(xs, 1), pick(xs, 5))
    print(build(int(sys.argv[1])))
    d = {"a": 1}
    try:
        print(d["b"])
    except KeyError as e:
        print("key", e, repr(e))


if __name__ == "__main__":
    main()
""", [["0"], ["5"]])


def test_uncaught_after_a_handled_one(tmp_path: Path):
    _compare(tmp_path, """
import sys


def main() -> None:
    try:
        raise ValueError("handled")
    except ValueError as e:
        print("handled", e)
    n = int(sys.argv[1])
    try:
        print(10 // n)
    except ValueError:
        print("no")
    print("unreached when n is 0")


if __name__ == "__main__":
    main()
""", [["5"], ["0"]])


# --- the generated C -------------------------------------------------------------------------------------------------

def _function_c(c: str, name: str) -> str:
    start = c.rindex(f"static int tpf_{name}(")
    return c[start:c.index("\n}\n", start)]


def test_a_function_with_no_try_generates_the_same_c(tmp_path: Path):
    plain = """
import sys


def f(n: int, s: str) -> int:
    t = s + str(n)
    xs = [n, n + 1]
    total = 0
    for i in range(len(xs)):
        total += xs[i] // (i + 1)
    if total > 3:
        raise ValueError("big " + t)
    return total + len(t)


def main() -> None:
    print(f(int(sys.argv[1]), "a"))


if __name__ == "__main__":
    main()
"""
    with_try = plain.replace("def main() -> None:", """def g(n: int) -> int:
    try:
        return 10 // n
    except ZeroDivisionError as e:
        print(e)
        return 0


def main() -> None:
    print(g(1))""")
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    a = _write(tmp_path / "a", plain)
    b = _write(tmp_path / "b", with_try)
    ca, cb = aot.generate(a), aot.generate(b)
    assert _function_c(ca, "f") == _function_c(cb, "f")
    assert "tp_catch" not in _function_c(cb, "f") and "tp_catch" in _function_c(cb, "g")
    assert "tp_catch" not in ca and "TPA_EXC_IN" not in ca


def test_a_try_whose_body_cannot_fail_has_no_handler_code(tmp_path: Path):
    src = _write(tmp_path, """
def f(s: str) -> int:
    try:
        x = len(s)
    except ValueError:
        x = 0
    return x


def main() -> None:
    print(f("a"))


if __name__ == "__main__":
    main()
""")
    assert "tp_catch" not in aot.generate(src)


# --- refusals --------------------------------------------------------------------------------------------------------

def _findings(tmp_path: Path, body: str, extra: str = "") -> list[tuple[int, str]]:
    src = _write(tmp_path, extra + "\n\ndef f(x: int, s: str) -> int:\n" + body +
                 "\n\ndef main() -> None:\n    print(f(1, \"a\"))\n\n\nif __name__ == \"__main__\":\n    main()\n")
    with pytest.raises(aot.AotError) as raised:
        aot.generate(src)
    return [(f.line, f.rule) for f in raised.value.findings]


T = "    try:\n        y = 1 // x\n"
REFUSED = [
    (T + "    except:\n        y = 0\n    return y\n", "aot/exc-base", 5),
    (T + "    except BaseException:\n        y = 0\n    return y\n", "aot/exc-base", 5),
    (T + "    except (ValueError, BaseException):\n        y = 0\n    return y\n", "aot/exc-base", 5),
    (T + "    except SystemExit:\n        y = 0\n    return y\n", "aot/exc-systemexit", 5),
    (T + "    except RecursionError:\n        y = 0\n    return y\n", "aot/exc-recursion", 5),
    (T + "    except KeyboardInterrupt:\n        y = 0\n    return y\n", "aot/exc-base", 5),
    (T + "    except OSError:\n        y = 0\n    return y\n", "aot/exc-base", 5),
    (T + "    except NotImplementedError:\n        y = 0\n    return y\n", "aot/exc-base", 5),
    (T + "    except NoSuchError:\n        y = 0\n    return y\n", "aot/exc-type", 5),
    (T + "    except s:\n        y = 0\n    return y\n", "aot/exc-type", 5),
    (T + "    except (ValueError, s):\n        y = 0\n    return y\n", "aot/exc-type", 5),
    (T + "    except ValueError:\n        y = 0\n    finally:\n        y = 1\n    return y\n", "aot/exception", 7),
    (T + "    finally:\n        y = 1\n    return y\n", "aot/exception", 5),
    (T + "    except* ValueError:\n        y = 0\n    return y\n", "aot/statement", 3),
    ("    with open('x') as fh:\n        pass\n    return 0\n", "aot/statement", 2),
    (T + "    except ValueError as e:\n        y = len(e.args)\n    return y\n", "aot/exc-use", 6),
    (T + "    except ValueError as e:\n        y = e.__traceback__\n    return 0\n", "aot/exc-use", 6),
    (T + "    except ValueError as e:\n        z = e\n    return 0\n", "aot/exc-use", 6),
    (T + "    except ValueError as e:\n        return foo(e)\n    return 0\n", "aot/exc-use", 6),
    (T + "    except ValueError as e:\n        y = e == e\n    return 0\n", "aot/exc-use", 6),
    (T + "    except ValueError as e:\n        y = 1\n    return len(str(e))\n", "aot/exc-name", 7),
    (T + "    except ValueError as e:\n        y = 1\n    print(e)\n    return 0\n", "aot/exc-name", 7),
    ("    e = 5\n" + T + "    except ValueError as e:\n        y = 1\n    return 0\n", "aot/exc-name", 5),
    (T + "    except ValueError as e:\n        try:\n            y = 1 // x\n        except KeyError as e:\n            y = 1\n    return 0\n",
     "aot/exc-name", 8),
    (T + "    except ValueError as e:\n        e = 5\n    return 0\n", "aot/exc-name", 6),
    (T + "    except ValueError as e:\n        y = f\"{e:>10}\"\n    return 0\n", "aot/exc-use", 6),
    (T + "    except ValueError as e:\n        y = isinstance(e, s)\n    return 0\n", "aot/exc-use", 6),
    (T + "    except ValueError as e:\n        raise ValueError(e)\n    return 0\n", "aot/exc-use", 6),
    (T + "    except ValueError:\n        raise ValueError('x') from s\n    return 0\n", "aot/exc-type", 6),
    (T + "    except ValueError:\n        raise ValueError('x') from foo()\n    return 0\n", "aot/exc-type", 6),
    ("    raise\n", "aot/exc-reraise", 2),
    ("    try:\n        y = 1\n    except ValueError:\n        y = 2\n    raise\n", "aot/exc-reraise", 6),
]


@pytest.mark.parametrize("body,rule,line", REFUSED, ids=[f"{i}-{r}" for i, (_, r, _) in enumerate(REFUSED)])
def test_refusals(tmp_path: Path, body: str, rule: str, line: int):
    # (a line of the body is the line of the program plus the two the helper adds before `def f`)
    found = _findings(tmp_path, body, "import sys")
    assert any(r == rule for _, r in found), found


def test_a_user_exception_class_is_refused_in_an_except_clause_for_now(tmp_path: Path):
    src = _write(tmp_path, """
class MyError(Exception):
    pass


def f() -> int:
    try:
        return 1
    except MyError:
        return 2


def main() -> None:
    print(f())


if __name__ == "__main__":
    main()
""")
    with pytest.raises(aot.AotError) as raised:
        aot.generate(src)
    assert {f.rule for f in raised.value.findings} & {"aot/exc-type", "aot/exception", "aot/inheritance"}


def test_default_mode_is_unaffected(tmp_path: Path):
    """The default (non-AOT) lowering still leaves `try` to CPython: the function is skipped, not compiled."""
    from typedpython import frontend
    src = tmp_path / "m.py"
    src.write_text(decorate_compiled(
        "def f(x: int) -> int:\n    try:\n        return 10 // x\n    except ZeroDivisionError:\n        return 0\n"))
    m = frontend.lower(src)
    assert "f" in m.skipped and not m.functions


def test_aot_check_accepts_try_except_and_keeps_finally_pending(tmp_path: Path):
    from typedpython import aotcheck
    ok = tmp_path / "ok.py"
    ok.write_text(decorate_compiled(
        "def f(x: int) -> int:\n    try:\n        return 10 // x\n    except (ZeroDivisionError, KeyError) as e:\n"
        "        print(e)\n        raise\n    else:\n        return 1\n"))
    fin = tmp_path / "fin.py"
    fin.write_text(decorate_compiled(
        "def f(x: int) -> int:\n    try:\n        return 10 // x\n    finally:\n        print(1)\n"))
    bad = tmp_path / "bad.py"
    bad.write_text(decorate_compiled(
        "def f(x: int) -> int:\n    try:\n        return 10 // x\n    except:\n        return 1\n"))
    assert not [f for f in aotcheck.check(ok).findings if "exc" in f.rule or f.rule == "aot/exception"]
    assert any(f.rule == "aot/exception" for f in aotcheck.check(fin).findings)
    assert any(f.rule == "aot/exc-base" for f in aotcheck.check(bad).findings)


def test_library_build_accepts_try_inside_an_export(tmp_path: Path):
    from typedpython.aot import program
    src = tmp_path / "lib.py"
    src.write_text("def f(x: int) -> int:\n    try:\n        return 100 // x\n    except ZeroDivisionError as e:\n"
                   "        print(e)\n        return -1\n")
    assert program.analyze(src, library=True).findings == []


# --- sanitizers and failure injection --------------------------------------------------------------------------------

LEAKY = """
import sys


def deep(n: int, s: str, xs: list[str]) -> str:
    t = s + str(n)
    xs.append(t)
    d = {t: n}
    if n == 0:
        raise ValueError("deep " + t + str(d))
    return deep(n - 1, t + "!", xs)


def handled(n: int) -> int:
    total = 0
    for i in range(n):
        xs: list[str] = []
        try:
            r = deep(i, "x" * i, xs)
            total += len(r)
        except ValueError as e:
            total += len(str(e)) + len(repr(e)) + len(xs)
        except KeyError:
            total -= 1
        else:
            total += 1
        try:
            total += int(str(i) + "z")
        except Exception as e:
            try:
                raise RuntimeError("again " + str(e))
            except RuntimeError as f:
                total += len(f"{f}")
    return total


def main() -> None:
    print(handled(int(sys.argv[1])))


if __name__ == "__main__":
    main()
"""


def test_leaky_corpus_matches_cpython(tmp_path: Path):
    _compare(tmp_path, LEAKY, [["0"], ["1"], ["4"], ["9"]])


def test_failure_injection_leaves_no_use_after_free_and_no_leak(tmp_path: Path):
    """Every n-th allocation of the process fails with MemoryError (`-DTPA_FAIL_AT`, `TPA_FAIL_AT=n`): the program catches it
    (`except Exception`) or ends with it; either way it ends cleanly (no signal, no sanitizer report). Under
    TP_SANITIZE=1 that checks every cleanup path of the corpus (the leak checker runs where the platform has one)."""
    _need_cc()
    src = _write(tmp_path, LEAKY)
    exe = aot.build(src, tmp_path / "leaky_bin", defines=("TPA_FAIL_AT",))
    ran = 0
    for n in range(0, 400, 3):
        env = _env()
        env["TPA_FAIL_AT"] = str(n)
        got = subprocess.run([str(exe), "6"], capture_output=True, env=env)
        ran += 1
        assert got.returncode in (0, 1), (n, got.returncode, got.stderr[-1500:])
        assert b"AddressSanitizer" not in got.stderr and b"LeakSanitizer" not in got.stderr \
            and b"runtime error" not in got.stderr, (n, got.stderr[-1500:])
        if got.returncode == 1:
            assert _last(got.stderr) == b"MemoryError", (n, got.stderr[-500:])
    assert ran > 100
