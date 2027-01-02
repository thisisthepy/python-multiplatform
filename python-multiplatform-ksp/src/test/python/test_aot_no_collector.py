"""SPEC N-17, PR-O2c (#735): an AOT program has no cycle collector. A class that can form a reference cycle is the error
`aot/cycle-possible`, unless it is in a module named with `--allow-collector`."""
import subprocess
import sys
from pathlib import Path

import pytest

from typedpython import aot, aotcheck
from typedpython.__main__ import main as cli

LIB = '''class Node:
    v: int
    next: "Node | None"
    prev: "Node | None"

    def __init__(self, v: int) -> None:
        self.v = v
        self.next = None
        self.prev = None


def tie(a: Node, b: Node) -> None:
    a.next = b
    b.prev = a
'''
APP = '''import lib


def main() -> None:
    for i in range(3000):
        a = lib.Node(i)
        b = lib.Node(2)
        lib.tie(a, b)
        if i == 2999:
            print(a.v + b.v)


if __name__ == "__main__":
    main()
'''
OWN = LIB + APP.split("import lib\n", 1)[1].replace("lib.", "")
SPAN_LIB = '''class Base:
    other: "Base | None"

    def __init__(self) -> None:
        self.other = None
'''
TREE = '''class Tree:
    v: int
    kids: list["Tree"]

    def __init__(self, v: int) -> None:
        self.v = v
        self.kids = []

    def add(self, kid: "Tree") -> None:
        self.kids.append(kid)


def main() -> None:
    t = Tree(1)
    t.add(Tree(2))
    print(len(t.kids))


if __name__ == "__main__":
    main()
'''


def _files(tmp_path: Path, **sources: str) -> Path:
    for name, text in sources.items():
        (tmp_path / f"{name}.py").write_text(text, encoding="utf-8")
    return tmp_path / "app.py"


def _errors(entry: Path, **options) -> list[aotcheck.Finding]:
    with pytest.raises(aot.AotError) as raised:
        aot.generate(entry, **options)
    return raised.value.findings


def test_a_class_that_can_form_a_cycle_is_an_error(tmp_path: Path):
    (f,) = _errors(_files(tmp_path, app=OWN))
    assert (f.rule, f.name, f.line, f.function) == ("aot/cycle-possible", "Node", 14, "tie")
    for part in ("`Node.next` and `Node.prev`", "line 14", "weakref.ref[Node]", "`--allow-collector app`"):
        assert part in f.message


def test_the_error_names_the_file_of_another_module(tmp_path: Path):
    (f,) = _errors(_files(tmp_path, app=APP, lib=LIB))
    assert (f.rule, Path(f.path).name, f.line) == ("aot/cycle-possible", "lib.py", 14)
    assert "tpm" not in f.message


def test_an_allowed_module_brings_the_collector_and_the_build_says_so(tmp_path: Path, capfd):
    entry = _files(tmp_path, app=APP, lib=LIB)
    exe = tmp_path / "prog"
    assert cli(["aot-build", str(entry), "-o", str(exe), "--allow-collector", "lib"]) == 0
    assert "the program has the cycle collector, for lib" in capfd.readouterr().err
    got = subprocess.run([str(exe)], capture_output=True, text=True)
    want = subprocess.run([sys.executable, str(entry)], capture_output=True, text=True)
    assert (got.returncode, got.stdout, got.stderr) == (0, want.stdout, "")


def test_a_program_without_such_a_class_has_no_collector(tmp_path: Path, capfd):
    entry = _files(tmp_path, app=TREE)
    used: list[str] = []
    assert "tpa_gc" not in aot.generate(entry, collector=used)
    assert used == []


def test_an_allowed_module_that_makes_no_cycle_brings_nothing(tmp_path: Path):
    entry = _files(tmp_path, app=APP.replace("        lib.tie(a, b)\n", ""), lib=LIB)
    used: list[str] = []
    assert "tpa_gc" not in aot.generate(entry, allow_collector=("lib",), collector=used)
    assert used == []


def test_the_programs_own_module_can_be_named(tmp_path: Path, capfd):
    entry = _files(tmp_path, app=OWN)
    exe = tmp_path / "prog"
    assert cli(["aot-check", str(entry), "--allow-collector", "app"]) == 0
    capfd.readouterr()
    assert cli(["aot-build", str(entry), "-o", str(exe), "--allow-collector", "app"]) == 0
    assert "the program has the cycle collector, for app" in capfd.readouterr().err
    got = subprocess.run([str(exe)], capture_output=True, text=True)
    want = subprocess.run([sys.executable, str(entry)], capture_output=True, text=True)
    assert (got.returncode, got.stdout, got.stderr) == (0, want.stdout, "")


def test_a_name_that_is_no_module_of_the_program_is_an_error(tmp_path: Path):
    found = _errors(_files(tmp_path, app=APP, lib=LIB), allow_collector=("libb",))
    assert [f.rule for f in found] == ["aot/allow-collector", "aot/cycle-possible"]


def test_a_cycle_through_the_users_class_names_the_users_field(tmp_path: Path):
    app = '''from lib import Base


class Mine(Base):
    link: Base | None

    def __init__(self) -> None:
        super().__init__()
        self.link = None


def main() -> None:
    a = Mine()
    b = Mine()
    a.link = b
    b.link = a
    print(a.link is b)


if __name__ == "__main__":
    main()
'''
    (f,) = _errors(_files(tmp_path, app=app, lib=SPAN_LIB), allow_collector=("lib",))
    assert f.rule == "aot/cycle-possible"
    assert "`Mine.link`" in f.message and "yours to change" in f.message
    assert Path(f.path).name == "app.py"


def test_aot_check_reports_it(tmp_path: Path):
    entry = _files(tmp_path, app=APP, lib=LIB)
    assert [f.rule for f in aotcheck.check(entry).findings if f.kind == "error"] == ["aot/cycle-possible"]
    assert not [f for f in aotcheck.check(entry, allow_collector=("lib",)).findings if f.kind == "error"]


THREADED = """import threading


class N:
    a: "N | None"

    def __init__(self) -> None:
        self.a = None


def unused(p: N, q: N) -> None:
    p.a = q


def tie() -> None:
    x = N()
    y = N()
    x.a = y
    y.a = x


def own(n: int) -> None:
    for i in range(n):
        x = N()
        x.a = N()


def main() -> None:
    %s


if __name__ == "__main__":
    main()
"""


@pytest.mark.parametrize("body", [
    "t = threading.Thread(target=tie)\n    t.start()\n    t.join()",
    "b = threading.Barrier(1, action=tie)\n    b.wait()",
])
def test_what_only_the_runtime_calls_is_read(tmp_path: Path, body: str):
    (f,) = _errors(_files(tmp_path, app=THREADED % body))
    assert (f.rule, f.function) == ("aot/cycle-possible", "tie")


def test_a_function_nothing_calls_refuses_nothing_in_a_program_with_threads(tmp_path: Path):
    entry = _files(tmp_path, app=THREADED % "t = threading.Thread(target=own, args=(3,))\n    t.start()\n    t.join()")
    assert "tpa_gc" not in aot.generate(entry)
