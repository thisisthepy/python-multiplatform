"""#699 (part of #443): AOT programs of several modules (typedpython/aot/link.py), functions, constants and classes."""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from test_aot_tier_s1 import _compare, _env, _need_cc
from typedpython import aot
from typedpython.aot import link

MAIN = '\n\nif __name__ == "__main__":\n    main()\n'


def _files(tmp_path: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        (tmp_path / f"{name}.py").write_text(text, encoding="utf-8")
    return tmp_path / "prog.py"


PROGRAM = {
    "shapes": '''"""Shapes."""
import math

import units
from units import SCALE as K, scaled

AREA_LIMIT = K * 2
_hidden = 7


def area(r: float) -> float:
    return math.pi * r ** 2 * units.SCALE


def max(a: int, b: int) -> int:             # this module's own name, not the builtin
    return a * 100 + b


def name() -> str:
    return __name__ + "/" + units.__name__


def both(AREA_LIMIT: int) -> int:           # a parameter hides the constant
    K = 5
    xs = [scaled for scaled in range(3)]      # hides the function in the comprehension only
    return AREA_LIMIT + K + _hidden + max(1, 2) + len(xs) + xs[2] + scaled(1)


if __name__ == "__main__":
    print("not run by an import")
''',
    "units": '''import math

SCALE = 3
LABEL: str = "caf\u00e9"


def scaled(x: int, by: int = 3) -> int:
    return x * by


def helper(n: int) -> int:
    return -n if n > 0 else math.floor(2.5)
''',
}
ENTRY = '''import math
import shapes
import units as u
from shapes import both, K as again
from units import helper as h


def helper(n: int) -> int:                  # the same name as in `units`
    return n + 1


def main() -> None:
    print(shapes.area(2.0), shapes.AREA_LIMIT, shapes._hidden, again)
    print(both(1), shapes.both(AREA_LIMIT=2), shapes.max(3, 4), max(3, 4))
    print(helper(1), h(1), h(0), u.scaled(4), u.scaled(by=2, x=5), shapes.units.scaled(1))
    print(shapes.name(), u.__name__, "\u00e9", u.LABEL, f"{u.SCALE}|{shapes.K}")
    shapes_total = sum([u.scaled(x) for x in range(3)])
    xs = [shapes.max(1, 0), u.SCALE]
    for u_x in sorted(xs):
        print(u_x, shapes_total, math.floor(1.5))
'''


def test_a_program_of_three_modules_prints_what_cpython_prints(tmp_path: Path):
    _files(tmp_path, PROGRAM)
    _compare(tmp_path, ENTRY + MAIN, [[]])


THREADS = {"jobs": '''def work(n: int) -> None:
    raise ValueError("x")
'''}


def test_the_entry_module_may_have_a_docstring(tmp_path: Path):
    entry = _files(tmp_path, {"one": "X = 4\n", "prog": '"""The program,\nin two lines."""\nimport one\n\n\ndef main() -> None:\n'
                                                         "    print(one.X)\n" + MAIN})
    _compare(tmp_path, entry.read_text(), [[]])


def test_the_name_of_a_thread_shows_the_function_as_it_is_written(tmp_path: Path):
    """The list of test_aot_shown_names.py, item 3 (1 and 2: the next test)."""
    _need_cc()
    entry = _files(tmp_path, {**THREADS, "prog": "import threading\n\nimport jobs\n\n\ndef main() -> None:\n"
                              "    t = threading.Thread(target=jobs.work, args=(1,))\n    t.start()\n    t.join()\n" + MAIN})
    exe = aot.build(entry, tmp_path / "prog_bin")
    line = "Exception in thread Thread-1 (work):"
    assert line in subprocess.run([sys.executable, str(entry)], capture_output=True, text=True).stderr.splitlines()
    assert line in subprocess.run([str(exe)], capture_output=True, text=True, env=_env()).stderr.splitlines()


CLASSES = {
    "tree": '''class Node:
    value: int
    left: "Node | None"
    right: 'Node | None'

    def __init__(self, value: int, left: "Node | None" = None, right: "Node | None" = None) -> None:
        self.value = value
        self.left = left
        self.right = right

    def total(self) -> int:
        n = self.value
        a = self.left
        if a is not None:
            n += a.total()
        b = self.right
        if b is not None:
            n += b.total()
        return n


class C:
    __secret: int
    Node: int                       # a field with the name of a class

    def __init__(self, n: int) -> None:
        self.__secret = n
        self.Node = n + 1

    def get(self) -> int:
        return self.__secret


def build(n: int) -> Node:
    if n == 0:
        return Node(0)
    return Node(n, build(n - 1))
''',
    "errors": '''class AppError(Exception):
    pass


class NotFound(AppError):
    def __init__(self, key: str) -> None:
        super().__init__("no " + key)
        self.key = key


class Guard:
    n: int

    def __init__(self) -> None:
        self.n = 0

    def __enter__(self) -> "Guard":
        return self

    def __exit__(self, t: type[BaseException] | None, v: BaseException | None, tb: object) -> None:
        if t is not None:
            print(t.__name__, t.__qualname__)


def find(key: str) -> int:
    if key == "x":
        raise NotFound(key)
    return len(key)
''',
}
CLASS_ENTRY = '''import sys

import errors
import tree
from errors import NotFound as Missing
from tree import Node


class C:                            # the same name as in `tree`
    x: int

    def __init__(self, x: int) -> None:
        self.x = x


def depth(n: Node | None) -> int:
    return 0 if n is None else 1 + depth(n.left)


def main() -> None:
    t: tree.Node = tree.build(4)
    print(t.total(), depth(t), tree.C(5).get(), tree.C(5).Node, C(7).x)
    nodes: list[tree.Node] = [Node(1), tree.Node(2)]
    for n in nodes:
        print(n.value)
    try:
        with errors.Guard():
            errors.find("x")
    except errors.AppError as e:
        print(repr(e), type(e).__name__, str(e), isinstance(e, Missing))
    try:
        raise Missing("y")
    except (errors.NotFound, ValueError) as e:
        print(type(e).__name__, e)
    if len(sys.argv) > 1:
        errors.find(sys.argv[1])
'''


def test_classes_of_imported_modules(tmp_path: Path):
    """The names test_aot_shown_names.py lists, of classes of an imported module. With an argument the program ends on an
    uncaught exception: `_compare` compares its last line, `errors.NotFound: no x`."""
    _files(tmp_path, CLASSES)
    _compare(tmp_path, CLASS_ENTRY + MAIN, [[], ["x"], ["abc"]])


BLOCK = """import errors
import tree as t
from errors import NotFound


def twice(n: int) -> int:
    i = n                           # a local, not the name of the block
    return i * 2


if __name__ == "__main__":
    with errors.Guard() as guard:
        print(guard.n)
    for i in range(3):
        print(i, twice(i), t.C(i).get())
    total = 0
    while total < 2:
        step = 1
        total += step
    a, b = total, total + 1
    print(a, b, [k * b for k in range(2)])
    try:
        errors.find("x")
    except NotFound as e:
        print(e, e.key)
"""


def test_the_names_the_entry_block_binds_are_names_of_the_module(tmp_path: Path):
    _files(tmp_path, CLASSES)
    _compare(tmp_path, BLOCK, [[]])


def test_a_name_of_the_entry_block_is_not_one_of_an_import(tmp_path: Path):
    out = _refused(tmp_path, {"prog": 'import a\n\nif __name__ == "__main__":\n    for a in range(2):\n        print(a)\n', "a": "K = 1\n"})
    assert any(x.startswith("prog.py:3:") and "bound twice" in x for x in out), out


def test_no_private_spelling_is_in_a_string_of_the_generated_c(tmp_path: Path):
    for files, entry in ((CLASSES, CLASS_ENTRY), (PROGRAM, ENTRY)):
        c = aot.generate(_files(tmp_path, {**files, "prog": entry + MAIN}))
        assert "tpm" in c
        assert not re.findall(r'"[^"\\n]*tpm\\d+_[^"\\n]*"', c)


def _refused(tmp_path: Path, files: dict[str, str]) -> list[str]:
    with pytest.raises(aot.AotError) as raised:
        aot.generate(_files(tmp_path, files))
    out = [aot.format_finding(f) for f in raised.value.findings]
    assert not any("tpm" in x for x in out if "aot/reserved" not in x), out
    return out


USE = "\n\ndef main() -> None:\n    print({})\n" + MAIN


@pytest.mark.parametrize("files, where, needle", [
    # cycles: direct, indirect, through the entry, of one module with itself
    ({"prog": "import a" + USE.format("a.f()"), "a": "import b\n", "b": "import a\n"}, "b.py:1", "a -> b -> a"),
    ({"prog": "import a" + USE.format("a.f()"), "a": "X = 1\nimport b\n", "b": "import c\n", "c": "from a import X\n"},
     "c.py:1", "a -> b -> c -> a"),
    ({"prog": "import a" + USE.format("a.f()"), "a": "import prog\n"}, "a.py:1", "prog -> a -> prog"),
    ({"prog": "import a" + USE.format("a.f()"), "a": "import a\n"}, "a.py:1", "a -> a"),
    # what a module may not do to another, or with one
    ({"prog": "import a\n\n\ndef main() -> None:\n    a.K = 2\n" + MAIN, "a": "K = 1\n"}, "prog.py:5", "does not assign"),
    ({"prog": "import a" + USE.format("a"), "a": "K = 1\n"}, "prog.py:4", "used as a value"),
    ({"prog": "import a" + USE.format("a.L"), "a": "K = 1\n"}, "prog.py:4", "no function, class or constant `L`"),
    ({"prog": "from a import L" + USE.format("L"), "a": "K = 1\n"}, "prog.py:1", "no function, class or constant `L`"),
    ({"prog": "import a" + USE.format("a.math.pi"), "a": "import math\n"}, "prog.py:4", "no function, class or constant `math`"),
    # import forms
    ({"prog": "from a import *" + USE.format("K"), "a": "K = 1\n"}, "prog.py:1", "import *"),
    ({"prog": "import a\nfrom . import b" + USE.format("a.K"), "a": "K = 1\n"}, "prog.py:2", "relative import"),
    ({"prog": "import a, math" + USE.format("a.K"), "a": "K = 1\n"}, "prog.py:1", "two statements"),
    ({"prog": "import a; X = 1" + USE.format("a.K"), "a": "K = 1\n"}, "prog.py:1", "line of its own"),
    ({"prog": "import string" + USE.format("string.K"), "string": "K = 1\n"}, "prog.py:1", "standard library"),
    # names: one import does not leak into another module, one name has one meaning
    ({"prog": "import a" + USE.format("a.f(1.5)"), "a": "def f(x: float) -> int:\n    return math.floor(x)\n"}
     | {"b": ""}, "a.py:2", "`math` is not defined in the module `a`"),
    ({"prog": "import a" + USE.format("math.pi"), "a": "import math\n\nK = 1\n"}, "prog.py:4", "`math` is not defined"),
    ({"prog": "from a import K\n\nK = 2" + USE.format("K"), "a": "K = 1\n"}, "prog.py:3", "bound twice"),
    ({"prog": "X = a.K\nimport a" + USE.format("X"), "a": "K = 1\n"}, "prog.py:1", "before line 2 binds it"),
    ({"prog": "import a" + USE.format("a.f(None)"), "a": 'class N:\n    v: int\n\n    def __init__(self) -> None:\n'
      '        self.v = 1\n\n\ndef f(n: """N | None""") -> int:\n    return 1\n'}, "a.py:8", "write it without quotes"),
    ({"prog": "import a" + USE.format("a.C(1)"), "a": "class C:\n    x: int\n\n    def __init__(self, x: int) -> None:\n"
      "        self.x = x\n"}, "prog.py:4", "which has no `__repr__`"),
    # names that are shown
    ({"prog": "import a" + USE.format("f'{a.K=}'"), "a": "K = 1\n"}, "prog.py:4", "prints the text"),
    ({"prog": "import a" + USE.format("a.K"), "a": "K = 1\ntpm1_a_K = 2\n"}, "a.py:2", "reserved"),
    # a diagnostic of the later passes: the file, the line and the names of the user
    ({"prog": "import a" + USE.format("a.f(1)"), "a": "\n\ndef f(n: int) -> int:\n    x = g(n)\n    return x\n\n\n"
      "def g(n: int) -> int:\n    yield n\n"}, "a.py:9", ""),
    ({"prog": "import a" + USE.format("a.K"), "a": "K = 1\nprint(K)\n"}, "a.py:2", "module-level"),
    ({"prog": "import a" + USE.format("a.K"), "a": "K = 1\nK = 2\n"}, "a.py:2", "first at line 1"),
    ({"prog": "import a" + USE.format("a.K"), "a": "K = (\n"}, "a.py:1", "does not parse"),
])
def test_what_is_refused_names_the_users_file(tmp_path: Path, files: dict[str, str], where: str, needle: str):
    out = _refused(tmp_path, files)
    assert any(x.startswith(where + ":") and needle in x for x in out), out


def test_a_program_of_one_module_is_not_touched(tmp_path: Path):
    assert link.link(_files(tmp_path, {"prog": "import math\n\nK = math.pi\n", "other": "K = 1\n"})) is None


def test_each_joined_line_has_its_file_and_line(tmp_path: Path):
    entry = _files(tmp_path, {**PROGRAM, "prog": ENTRY + MAIN})
    joined = link.link(entry)
    assert joined is not None and not joined.findings
    lines = joined.source.split("\n")
    assert len(lines) == len(joined.lines)
    assert joined.lines[0] == ("prog.py", 1) and lines[0] == ""     # what is said of the whole program is said at line 1
    assert list(dict.fromkeys(p for p, _ in joined.lines[1:])) == ["units.py", "shapes.py", "prog.py"]
    for i, text in enumerate(lines, 1):
        path, line = joined.locate(i)
        if text:                                    # (a dropped import is an empty line)
            assert link.shown(text, path.removesuffix(".py"))[:4] == (tmp_path / path).read_text().split("\n")[line - 1][:4]


def test_a_private_name_gives_the_original_back():
    p = link.private("a_b", "_c")
    assert p == "tpm3_a_b__c"
    assert link.shown(f"the call of `{p}`") == "the call of `a_b._c`"
    assert link.shown(p, "a_b") == link.shown(p, qualified=False) == "_c"
    assert link.shown("tpm9_x tpm") == "tpm9_x tpm"
