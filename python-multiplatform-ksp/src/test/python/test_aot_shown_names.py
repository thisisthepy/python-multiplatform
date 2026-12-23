"""#699 (part of #443): every place where a running AOT program shows the name of one of its own functions, classes or
constants. The source link (typedpython/aot/link.py) gives the names of an imported module a private spelling, so each of
these must show the original: this list, and what it prints for a program of one module, is fixed here first.

Shown at run time:
  1. `repr(e)` and `type(e).__name__` of a program's exception class, and `t.__name__` / `t.__qualname__` of the class
     `__exit__` is given: the bare name
  2. the last line of an uncaught exception: the qualified name (`module.Class`, bare in the entry module)
  3. "Exception in thread Thread-1 (target):" of an unnamed thread: the name of the function
  4. `f"{NAME=}"`: the text of the expression
Refused, so nothing is shown: `__name__`, `__file__`, `f.__name__`, `type(x).__name__` of an instance, its default repr.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from test_aot_tier_s1 import _compare, _write
from typedpython import aot

EXCEPTIONS = """
class MyErr(Exception):
    pass


class W:
    n: int

    def __init__(self) -> None:
        self.n = 0

    def __enter__(self) -> "W":
        return self

    def __exit__(self, t: type[BaseException] | None, v: BaseException | None, tb: object) -> None:
        if t is not None:
            print(t.__name__, t.__qualname__)


LIMIT = 3


def main() -> None:
    try:
        with W():
            raise MyErr("in")
    except MyErr as e:
        print(repr(e))
    try:
        raise MyErr("x")
    except MyErr as e:
        print(repr(e), type(e).__name__, str(e))
    print(f"{LIMIT=} {LIMIT + 1=}")


if __name__ == "__main__":
    main()
"""

UNCAUGHT = """
class MyErr(Exception):
    pass


def main() -> None:
    raise MyErr("boom")


if __name__ == "__main__":
    main()
"""

THREAD = """
import threading


def work(n: int) -> None:
    raise ValueError("x")


def main() -> None:
    t = threading.Thread(target=work, args=(1,))
    t.start()
    t.join()
    print("joined")


if __name__ == "__main__":
    main()
"""


def _stderr(tmp_path: Path, source: str) -> tuple[list[str], list[str]]:
    """The lines of standard error, compiled and in CPython."""
    src = _write(tmp_path, source)
    exe = aot.build(src, tmp_path / "prog_bin")
    run = lambda *cmd: subprocess.run(cmd, capture_output=True, text=True).stderr.splitlines()    # noqa: E731
    return run(str(exe)), run(sys.executable, str(src))


def test_the_names_of_an_exception_and_of_a_constant(tmp_path: Path):
    _compare(tmp_path, EXCEPTIONS, [[]])


def test_the_last_line_of_an_uncaught_exception(tmp_path: Path):
    ours, theirs = _stderr(tmp_path, UNCAUGHT)
    assert ours[-1] == theirs[-1] == "MyErr: boom"


def test_the_function_in_the_name_of_a_thread(tmp_path: Path):
    ours, theirs = _stderr(tmp_path, THREAD)
    line = "Exception in thread Thread-1 (work):"
    assert line in theirs
    assert line in ours


@pytest.mark.parametrize("expression", ["__name__", "__file__", "g.__name__", "type(c).__name__", "c"])
def test_no_other_name_is_shown(tmp_path: Path, expression: str):
    source = ("class C:\n    x: int\n\n    def __init__(self) -> None:\n        self.x = 1\n\n\n"
              "def g() -> None:\n    pass\n\n\n"
              f"def main() -> None:\n    c = C()\n    print({expression})\n    print(c.x)\n\n\n"
              'if __name__ == "__main__":\n    main()\n')
    with pytest.raises(aot.AotError):
        aot.generate(_write(tmp_path, source))
