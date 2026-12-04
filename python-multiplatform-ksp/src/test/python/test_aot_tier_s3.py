"""TypedPython AOT, tier S step 3a (PR-S3a, #443): `raise` of built-in exception classes, `assert`, the uncaught
exception's final line, `sys.exit("message")` and `raise SystemExit(...)` (docs/design/typedpython-aot.md 4.3.3;
agent proposal, not owner-confirmed). Tier S3 is in 1.0 (owner, 2026-11-21 21:55).

Every program is differential: built with the AOT mode and run beside the reference CPython on the same arguments;
the exit status, standard output (bytes) and the last line of standard error are compared (owner decision D4: no
traceback lines). Red before S3a: every program is refused (`raise` / `assert` were `aot/statement`).
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import decorate_compiled
from test_aot_tier_s1 import _compare, _env, _last, _need_cc, _write
from typedpython import aot, aotexc

CLASSES = ["BaseException", "Exception", "ArithmeticError", "ZeroDivisionError", "OverflowError", "LookupError",
           "IndexError", "KeyError", "ValueError", "UnicodeError", "TypeError", "RuntimeError", "AssertionError",
           "MemoryError"]


def _raises_program() -> str:
    """One function per message shape; `main` runs the case named by argv[1] after some output."""
    lines = ["import sys", "", ""]
    cases: list[str] = []
    for c in CLASSES:
        cases += [f"raise {c}(\"m {c}\")", f"raise {c}()", f"raise {c}", f"raise {c}(\"\")"]
    cases += [
        "raise KeyError(\"a'b\")", "raise KeyError(42)", "raise KeyError(-7)", "raise KeyError(True)",
        "raise KeyError(1.5)", "raise KeyError(\"x\\ny\")", "raise KeyError(\"\")", "raise KeyError(2 ** 70)",
        "raise ValueError(\"line1\\nline2\")",
        "raise ValueError(\"d\\u00e9j\\u00e0 \\u4e16\\u754c \\U0001F600\")",
        "raise ValueError(\"x\" + chr(0xDC80) + \"y\" + chr(0xD800))",
        "raise KeyError(\"x\" + chr(0xDC80))",
        "raise ValueError(\"long \" * 400)",
        "raise ValueError(\"a\" + chr(0) + \"b\")",
        "raise ValueError(f\"n={n} {n * 2.5} {n > 3}\")",
        "raise ValueError(str(n) + \"!\")",
        "raise TypeError(name)", "raise IndexError(name + \"?\")",
    ]
    for i, body in enumerate(cases):
        lines += [f"def case{i}(n: int, name: str) -> int:", f"    {body}", ""]
    lines += ["def run(k: int, n: int, name: str) -> int:"]
    for i in range(len(cases)):
        lines.append(f"    if k == {i}:")
        lines.append(f"        return case{i}(n, name)")
    lines += ["    return k", "", "",
              "def main() -> None:",
              "    print(\"before\")",
              "    k = int(sys.argv[1])",
              "    print(run(k, 5, \"nm\"))",
              "    print(\"after\")", "", "",
              "if __name__ == \"__main__\":", "    main()", ""]
    return "\n".join(lines), len(cases)


def test_raise_of_every_class_and_message_shape(tmp_path: Path):
    """`raise C(msg)`, `raise C()`, `raise C`, `raise C("")` for every class of the table, KeyError's repr text, a
    message with a newline, non-ASCII text, an astral character, a lone surrogate, a NUL, a message over 1024 bytes,
    an f-string. The output written before the raise is flushed; the text of the last line is CPython's."""
    src, n = _raises_program()
    _compare(tmp_path, src, [[str(k)] for k in range(n + 1)])


def test_raise_inside_nested_calls_and_loops(tmp_path: Path):
    _compare(tmp_path, """
import sys


def inner(i: int) -> int:
    if i == 3:
        raise ValueError("inner at " + str(i))
    return i * 2


def mid(xs: list[int]) -> int:
    total = 0
    for x in xs:
        total += inner(x)
        print("partial", total)
    return total


def unused(i: int) -> None:
    if i > 1:
        raise RuntimeError("unused result")


def check(n: int) -> int:
    if n > 2:
        raise ValueError("check " + str(n))
    return n + 1


def invariant(n: int) -> int:
    total = 0
    for i in range(3):
        print("iteration", i)
        y = check(n)
        total += y + i
    return total


def dead_result(n: int) -> None:
    print("before")
    z = check(n)
    print("after")


def main() -> None:
    k = int(sys.argv[1])
    short = [0, 1, 2]
    long = [0, 1, 2, 3, 4]
    if k == 0:
        print(mid(short))
    if k == 1:
        print(mid(long))
    if k == 2:
        unused(0)
        print("fine")
        unused(2)
        print("not reached")
    if k == 4:
        print(invariant(1))
    if k == 5:
        print(invariant(7))
    if k == 6:
        dead_result(7)
    if k == 3:
        s = ""
        i = 0
        while True:
            s += "ab"
            i += 1
            if len(s) > 8:
                raise OverflowError(s)


if __name__ == "__main__":
    main()
""", [[str(k)] for k in range(7)])


def test_raise_leaves_no_leak_with_owned_values_alive(tmp_path: Path):
    """Strings, lists and dicts held by the frames the exception passes through are released (the sanitizer job
    runs this under LeakSanitizer and AddressSanitizer)."""
    _compare(tmp_path, """
import sys


class Box:
    __slots__ = ("n", "name")
    n: int
    name: str

    def __init__(self, n: int, name: str) -> None:
        self.n = n
        self.name = name


def build(n: int) -> int:
    xs = [i * 2 for i in range(n)]
    d = {"a": n, "b": n + 1}
    s = "item-" + str(n)
    b = Box(n, "box" + str(n))
    parts = s.split("-")
    if n > 2:
        raise LookupError(s + " " + b.name + " " + str(len(xs)) + " " + parts[0] + str(d["a"]))
    return len(parts)


def main() -> None:
    k = int(sys.argv[1])
    for i in range(k):
        print(build(i))


if __name__ == "__main__":
    main()
""", [["2"], ["5"]])


def test_assert_forms(tmp_path: Path):
    """`assert c` and `assert c, msg` (str, int, float, bool, f-string, a message that is evaluated only when the
    assertion fails), truthiness of int and str tests."""
    _compare(tmp_path, """
import sys

CALLS = 0


def note(s: str) -> str:
    print("evaluated", s)
    return s


def run(k: int) -> int:
    n = k - 3
    if k == 0:
        assert n < 0
        assert n < 0, note("never")
        return 0
    if k == 1:
        assert n > 0
    if k == 2:
        assert n > 0, "plain message"
    if k == 3:
        assert n > 0, n
    if k == 4:
        assert n < 0, 2.5
    if k == 5:
        assert n > 5, True
    if k == 6:
        assert n > 5, f"n={n} twice={n * 2}"
    if k == 7:
        assert n > 5, note("lazy") + "!"
    if k == 8:
        assert 0, "zero is false"
    if k == 9:
        assert "", "empty str is false"
    if k == 10:
        xs: list[int] = []
        assert len(xs) > 0, "empty list"
    if k == 11:
        s = "abc"
        assert s and n > 0, s
    if k == 12:
        assert not (n < 100), "not"
    if k == 13:
        assert n > 5, "a" + chr(0xDC80)
    if k == 14:
        assert n > 5, ""
    return k


def main() -> None:
    k = int(sys.argv[1])
    print(run(k))


if __name__ == "__main__":
    main()
""", [[str(k)] for k in range(15)])


def test_assert_narrows_like_a_guard(tmp_path: Path):
    """`assert x is not None` narrows a `str | None` for the code after it; an interval fact of an assert is a guard
    the verifier uses, so no overflow check is needed where it proves one away (the results are CPython's)."""
    _compare(tmp_path, """
import sys


def length(s: str | None) -> int:
    assert s is not None
    return len(s) + len(s.upper())


def pick(s: str | None, t: str | None) -> str:
    assert s is not None and t is not None, "both"
    return s + t


def bounded(i: int, n: int) -> int:
    assert 0 <= i < n
    assert n < 1000
    return i * n + 1


def first(xs: list[str]) -> str | None:
    if xs:
        return xs[0]
    return None


def main() -> None:
    k = int(sys.argv[1])
    a = first(["abc"]) if k > 0 else None
    b = first([]) if k > 1 else first(["q"])
    if k == 0:
        print(length(a))
    if k == 1:
        print(length(a), pick(a, b))
    if k == 2:
        print(pick(a, b))
    if k == 3:
        print(bounded(3, 10), bounded(9, 10))
        print(bounded(10, 10))
    if k == 4:
        print(bounded(2, 5000))


if __name__ == "__main__":
    main()
""", [[str(k)] for k in range(5)])


def test_assert_inside_a_method_and_a_class_field(tmp_path: Path):
    _compare(tmp_path, """
import sys


class Counter:
    __slots__ = ("limit", "n")
    limit: int
    n: int

    def __init__(self, limit: int) -> None:
        assert limit > 0, "limit must be positive"
        self.limit = limit
        self.n = 0

    def step(self) -> int:
        self.n = self.n + 1
        assert self.n <= self.limit, "over the limit: " + str(self.n)
        return self.n


def main() -> None:
    k = int(sys.argv[1])
    c = Counter(k)
    for i in range(3):
        print(c.step())


if __name__ == "__main__":
    main()
""", [["0"], ["2"], ["3"]])


EXITS = """
import sys


def code(k: int) -> int:
    return k * 3 - 2


def run(k: int, text: str) -> None:
    if k == 0:
        sys.exit(0)
    if k == 1:
        sys.exit(1)
    if k == 2:
        sys.exit(2)
    if k == 3:
        sys.exit(255)
    if k == 4:
        sys.exit(256)
    if k == 5:
        sys.exit(-1)
    if k == 6:
        sys.exit("fatal: " + text)
    if k == 7:
        sys.exit("")
    if k == 8:
        sys.exit(None)
    if k == 9:
        sys.exit()
    if k == 10:
        sys.exit(True)
    if k == 11:
        sys.exit(code(k))
    if k == 12:
        sys.exit(2 ** 40 + 3)
    if k == 13:
        sys.exit("d\\u00e9j\\u00e0 \\u4e16\\u754c \\U0001F600")
    if k == 14:
        sys.exit("a" + chr(0xDC80))
    if k == 15:
        sys.exit("multi\\nline")
    if k == 16:
        raise SystemExit
    if k == 17:
        raise SystemExit()
    if k == 18:
        raise SystemExit(7)
    if k == 19:
        raise SystemExit("raised exit")
    if k == 20:
        raise SystemExit(None)
    if k == 21:
        raise SystemExit(-3)
    if k == 22:
        raise SystemExit(False)
    if k == 23:
        raise SystemExit(f"code {k}")


def main() -> None:
    print("start")
    run(int(sys.argv[1]), "argv text")
    print("end")


if __name__ == "__main__":
    main()
"""


def test_sys_exit_and_system_exit_statuses_and_messages(tmp_path: Path):
    """Exit statuses 0, 1, 2, 255, 256 (wraps to 0), a negative int, a bool, an int over 32 bits; a str argument is
    written to standard error with a newline and the status is 1; `raise SystemExit(...)` equals `sys.exit(...)`.
    Standard output written before is flushed."""
    _compare(tmp_path, EXITS, [[str(k)] for k in range(24)] + [["24"]])


def test_uncaught_text_is_flushed_after_stdout_and_exit_status_is_one(tmp_path: Path):
    _need_cc()
    src = _write(tmp_path, """
import sys


def main() -> None:
    for i in range(3):
        print("line", i)
    raise ValueError("boom")


if __name__ == "__main__":
    main()
""")
    exe = aot.build(src, tmp_path / "bin")
    nat = subprocess.run([str(exe)], capture_output=True, env=_env())
    py = subprocess.run([sys.executable, str(src)], capture_output=True)
    assert nat.returncode == py.returncode == 1
    assert nat.stdout == py.stdout == b"line 0\nline 1\nline 2\n"
    assert _last(nat.stderr) == _last(py.stderr) == b"ValueError: boom"
    assert nat.stderr == b"ValueError: boom\n"                   # option A: the final line only (owner decision D4)


def test_class_table_ids_are_pre_order_and_subtrees_are_contiguous():
    ids, sizes = aotexc.ID, aotexc.SIZE
    assert sorted(ids.values()) == list(range(1, len(ids) + 1))
    for name, parent in aotexc.PARENT.items():
        if parent is not None:
            assert ids[parent] < ids[name]                      # parents first
            assert ids[parent] <= ids[name] < ids[parent] + sizes[parent]
    for name in ids:
        inside = {n for n in ids if ids[name] <= ids[n] < ids[name] + sizes[name]}
        want = {n for n in ids if _is_sub(n, name)}
        assert inside == want, name                              # the range is exactly the subclasses
    # CPython agrees about the hierarchy
    import builtins
    for name, parent in aotexc.PARENT.items():
        if parent is not None:
            assert getattr(builtins, name).__base__ is getattr(builtins, parent), name


def _is_sub(n: str, base: str) -> bool:
    while n is not None:
        if n == base:
            return True
        n = aotexc.PARENT[n]
    return False


def test_runtime_header_ids_match_the_table():
    header = (Path(aotexc.__file__).parent / "runtime" / "tp_aot.h").read_text()
    found = {m.group(1): int(m.group(2)) for m in re.finditer(r"#define TPA_(\w+Error|\w*Exception|SystemExit) (\d+)", header)}
    assert found == dict(aotexc.ID)


# --- refusals --------------------------------------------------------------------------------------

def _findings(tmp_path: Path, body: str, extra: str = "") -> list[tuple[int, str]]:
    src = _write(tmp_path, extra + "\n\ndef f(x: int, s: str) -> int:\n" + body +
                 "\n\ndef main() -> None:\n    print(f(1, \"a\"))\n\n\nif __name__ == \"__main__\":\n    main()\n")
    with pytest.raises(aot.AotError) as raised:
        aot.generate(src)
    return [(f.line, f.rule) for f in raised.value.findings]


REFUSED = [
    ("    raise ValueError(5)\n", "aot/exc-args"),
    ("    raise ValueError(x, s)\n", "aot/exc-args"),
    ("    raise ValueError(*[s])\n", "aot/exc-args"),
    ("    raise ValueError(msg=s)\n", "aot/exc-args"),
    ("    raise KeyError(None)\n", "aot/exc-args"),
    ("    raise UnicodeEncodeError('a')\n", "aot/exc-args"),
    ("    raise SystemExit(1, 2)\n", "aot/exc-args"),
    ("    raise 5\n", "aot/exc-type"),
    ("    raise s\n", "aot/exc-type"),
    ("    raise f\n", "aot/exc-type"),
    ("    raise ValueError.__class__\n", "aot/exc-type"),
    ("    raise NoSuchError('x')\n", "aot/exc-type"),
    ("    raise\n", "aot/exc-reraise"),
    ("    raise KeyboardInterrupt\n", "aot/exc-base"),
    ("    raise StopIteration()\n", "aot/exc-base"),
    ("    raise OSError('x')\n", "aot/exc-base"),
    ("    raise NotImplementedError('x')\n", "aot/exc-base"),
    ("    raise ValueError('x') from None\n", "aot/exception"),
    ("    raise ValueError('x') from ValueError('y')\n", "aot/exception"),
    ("    sys.exit(1.5)\n", "aot/exc-type"),
]


@pytest.mark.parametrize("body,rule", REFUSED, ids=[f"{i}-{r}" for i, (_, r) in enumerate(REFUSED)])
def test_refusals_of_raise_forms(tmp_path: Path, body: str, rule: str):
    found = _findings(tmp_path, body + "    return 0\n", "import sys")
    assert any(r == rule and line == 4 for line, r in found), found


def test_a_user_exception_class_is_refused_for_now(tmp_path: Path):
    src = _write(tmp_path, """
class MyError(Exception):
    pass


def f() -> int:
    raise MyError("x")


def main() -> None:
    print(f())


if __name__ == "__main__":
    main()
""")
    with pytest.raises(aot.AotError) as raised:
        aot.generate(src)
    assert {f.rule for f in raised.value.findings} >= {"aot/exc-type"}


@pytest.mark.parametrize("stmt", ["try:\n        pass\n    finally:\n        pass", "try:\n        pass\n    except ValueError:\n        pass",
                                  "with open('x') as fh:\n        pass"])
def test_try_and_with_stay_refused(tmp_path: Path, stmt: str):
    src = _write(tmp_path, f"def f() -> int:\n    {stmt}\n    return 0\n\n\ndef main() -> None:\n    print(f())\n\n\n"
                           "if __name__ == \"__main__\":\n    main()\n")
    with pytest.raises(aot.AotError) as raised:
        aot.generate(src)
    assert any(f.line == 2 for f in raised.value.findings)


def test_raise_with_a_wrong_argument_type_names_the_line(tmp_path: Path):
    found = _findings(tmp_path, "    raise ValueError(x + 1)\n    return 0\n")
    assert (2, "aot/exc-args") in found, found


def test_library_build_refuses_system_exit_but_accepts_raise_and_assert(tmp_path: Path):
    from typedpython.aot import program
    src = tmp_path / "lib.py"
    src.write_text("def f(x: int) -> int:\n    assert x >= 0, 'negative'\n    if x > 9:\n        raise ValueError('big')\n"
                   "    return x\n\n\ndef g(x: int) -> int:\n    raise SystemExit(x)\n")
    found = program.analyze(src, library=True).findings
    assert [(f.rule, f.line) for f in found] == [("aot/library-exit", 9)], found


def test_default_mode_is_unaffected(tmp_path: Path):
    """The default (non-AOT) lowering still leaves `raise` / `assert` to CPython: the function is skipped, not compiled."""
    from typedpython import frontend
    src = tmp_path / "m.py"
    src.write_text(decorate_compiled("def f(x: int) -> int:\n    assert x > 0\n    if x > 9:\n        raise ValueError('big')\n    return x\n"))
    m = frontend.lower(src)
    assert "f" in m.skipped and not m.functions
