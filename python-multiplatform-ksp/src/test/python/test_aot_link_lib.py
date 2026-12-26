"""#699 step 3: `aot-lib` and the diagnostics (`--explain-lists`, `--explain-alloc`, `--report`) for several modules."""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest

from test_aot_lib import Lib
from test_aot_link import _files
from test_aot_tier_s1 import _need_cc
from typedpython import aot
from typedpython.aot import library, link

MODULES = {
    "geo": '''"""Geometry."""
import math

import units

LIMIT = units.SCALE * 50


class Rect:
    w: float
    h: float

    def __init__(self, w: float, h: float) -> None:
        self.w = w
        self.h = h

    def area(self) -> float:
        return self.w * self.h * units.SCALE


class TooBig(ValueError):
    pass


def check(n: int) -> int:
    if n > LIMIT:
        raise TooBig(f"{n} is past {LIMIT}")
    if n < 0:
        raise ValueError("negative")
    return n


def root(x: float) -> float:
    return math.sqrt(x)


def squares(n: int) -> list[int]:
    xs = [0] * n
    for i in range(n):
        xs[i] = i * i
    return xs


def unused(n: int):                     # nothing exported reaches it: not compiled, not refused
    yield n
''',
    "units": "SCALE = 2\n",
    "prog": '''"""The library."""
import geo
from geo import TooBig, check as checked
from units import SCALE


def area(w: float, h: float) -> float:
    r = geo.Rect(w, h)
    return r.area()


def twice(n: int) -> int:
    return checked(n) * SCALE


def caught(n: int) -> int:
    try:
        return checked(n)
    except TooBig:
        return -1


def root(x: float) -> float:            # the same name as one in geo
    return geo.root(x) + 1.0


def squares(n: int) -> list[int]:
    return geo.squares(n)
''',
}
EXPORTS = ["area", "twice", "caught", "root", "squares"]


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    _need_cc()
    d = tmp_path_factory.mktemp("linked")
    entry = _files(d, MODULES)
    files = library.build_library(entry, d / "out", exports=EXPORTS, prefix="lk", emit_c=d / "lk.c")
    sys.path.insert(0, str(d))
    try:
        yield Lib(files), importlib.import_module("prog"), files, d / "lk.c"
    finally:
        sys.path.remove(str(d))
        for name in MODULES:
            sys.modules.pop(name, None)


@pytest.mark.parametrize("name, args", [("area", (2.0, 3.5)), ("twice", (100,)), ("twice", (101,)), ("twice", (-1,)),
                                        ("caught", (101,)), ("caught", (7,)), ("caught", (-1,)), ("root", (9.0,)),
                                        ("root", (-1.0,))])
def test_an_export_gives_what_cpython_gives(built, name, args):
    lib, ref, _, _ = built
    try:
        expected = (0, [getattr(ref, name)(*args)], None)
    except Exception as e:              # (`last_error` gives CPython's qualified name, as the uncaught line has it)
        cls = type(e)
        expected = (-1, None, (cls.__name__ if cls.__module__ == "builtins" else f"{cls.__module__}.{cls.__name__}", str(e)))
    status, outs = lib.raw(name, *args)
    assert (status, outs if status == 0 else None, lib.error() if status else None) == expected


def test_a_list_made_in_another_module(built):
    lib, ref, _, _ = built
    status, outs = lib.raw("squares", 5)
    assert status == 0
    assert [lib.get(outs[0], i) for i in range(5)] == [(0, x) for x in ref.squares(5)]
    lib.il.release(outs[0])


def test_the_header_and_the_description_have_the_users_names_and_lines(built):
    _, _, files, c = built
    lines = MODULES["prog"].split("\n")
    for f in files_functions(files):
        assert lines[f["line"] - 1].startswith(f"def {f['name']}("), f
        assert f["symbol"] == f"lk_{f['name']}"
    for path in (files.header, files.description):
        assert "tpm" not in path.read_text(encoding="utf-8")
    assert not [ln for ln in c.read_text(encoding="utf-8").split("\n") if '"' in ln and "tpm" in ln.split('"')[1]]


def files_functions(files):
    return json.loads(files.description.read_text(encoding="utf-8"))["functions"]


@pytest.mark.parametrize("name", ["check", "checked", "geo", "SCALE", "tpm3_geo_check"])
def test_only_functions_of_the_entry_module_are_exported(tmp_path: Path, name: str):
    with pytest.raises(aot.AotError) as raised:
        aot.generate_library(_files(tmp_path, MODULES), exports=[name], prefix="lk")
    assert [(f.path, f.line, f.rule) for f in raised.value.findings] == [("prog.py", 1, "aot/export")]
    assert f"`{link.shown(name)}` is" in str(raised.value)


def test_a_finding_in_an_imported_module_names_its_file(tmp_path: Path):
    source = dict(MODULES, prog=MODULES["prog"] + "\n\ndef bad(n: int) -> int:\n    for x in geo.unused(n):\n        n += x\n"
                                                  "    return n\n")
    with pytest.raises(aot.AotError) as raised:
        aot.generate_library(_files(tmp_path, source), exports=["bad"], prefix="lk")
    line = MODULES["geo"].split("\n").index("def unused(n: int):                     # nothing exported reaches it: "
                                             "not compiled, not refused") + 1
    assert any(f.path == "geo.py" and f.line in (line, line + 1) for f in raised.value.findings), raised.value
    assert "tpm" not in str(raised.value)


PROGRAM = {
    "work": '''class Box:
    n: int

    def __init__(self, n: int) -> None:
        self.n = n


def fill(b: Box) -> None:
    b.n += 1


def made(n: int) -> int:
    xs = [n, n + 1]
    b = Box(xs[0])
    fill(b)
    return b.n + xs[1]
''',
    "prog": '''import threading

import work


def main() -> None:
    ys = [1, 2]
    c = work.Box(ys[0])
    t = threading.Thread(target=work.fill, args=(c,))
    t.start()
    t.join()
    print(c.n, work.made(3))


if __name__ == "__main__":
    main()
''',
}


def test_the_diagnostics_have_the_users_names_and_lines(tmp_path: Path):
    entry = _files(tmp_path, PROGRAM)
    lists, alloc, shared = aot.explain_lists(entry), aot.explain_alloc(entry), aot.explain_shared(entry)
    assert "tpm" not in lists + alloc + shared
    assert "main.ys (line 7)" in lists and "work.made.xs (line 13 of work.py)" in lists, lists
    at = [ln.split(" ")[0] for ln in alloc.splitlines()]        # (`--explain-alloc` gives the line of the `def`)
    assert "main:6" in at and "work.made:12" in at, alloc
    at = [ln.split(" ")[0] for ln in shared.splitlines()]
    assert "main:8" in at and "work.made:14" in at, shared
    assert "work.Box(" in alloc


def test_the_list_diagnostic_of_a_library(tmp_path: Path):
    text = aot.explain_lists(_files(tmp_path, MODULES), exports=["squares"], prefix="lk")
    assert "tpm" not in text and "of geo.py" in text and "the result of the export `squares`" in text, text


def test_a_field_an_imported_class_may_leave_unassigned_names_its_file(tmp_path: Path):
    """#701 across modules."""
    entry = _files(tmp_path, {"box": "class Box:\n    n: int\n\n    def __init__(self, n: int) -> None:\n        if n:\n"
                                     "            self.n = n\n",
                              "prog": "import box\n\n\ndef main() -> None:\n    print(box.Box(0).n)\n\n\n"
                                      'if __name__ == "__main__":\n    main()\n'})
    with pytest.raises(aot.AotError) as raised:
        aot.generate(entry)
    found = [f for f in raised.value.findings if f.rule == "aot/unset-field"]
    assert [(f.path, f.line) for f in found] == [("box.py", 4)] and "tpm" not in str(raised.value)
    assert "the field `n` of `Box` (declared at line 2)" in found[0].message
