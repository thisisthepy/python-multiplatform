"""Functions of a native library (issue #443, docs/design/typedpython-aot-native-library.md, step 1): the same text runs in CPython
through `ctypes` and as an AOT executable, and both print the same. SPEC N-17."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from typedpython import aot, aotextern, cbuild, extern
from typedpython.__main__ import main

MAIN_PY = Path(extern.__file__).parents[1]

LIBRARY = """
#include <stdint.h>
#if defined(_WIN32)
#define API __declspec(dllexport)
#else
#define API
#endif
static int64_t calls;
API int64_t add(int64_t a, int64_t b) { return (int64_t)((uint64_t)a + (uint64_t)b); }
API int64_t rc(void) { return 11; }
API int64_t out(int64_t x) { return x + 1; }
API int64_t t0(int64_t x) { return x + 2; }
API int64_t least(void) { return INT64_MIN; }
API double half(double x) { return x / 2; }
API uint8_t flip(uint8_t x) { return x ? 0 : 4; }
API int64_t next_number(int64_t step) { calls += step; return calls; }
"""

PROGRAM = '''"""a program that calls a native library"""
import sys
from typedpython import extern

lib = extern.library("mathlib")


@lib.function("add")
def plus(a: int, b: int) -> int: ...


@lib.function("least")
def least() -> int:
    """the smallest int64"""
    ...


@lib.function("half")
def half(x: float) -> float: ...


@lib.function("flip")
def flip(x: bool) -> bool: ...


@lib.function("next_number")
def next_number(step: int) -> int: ...


def total(n: int) -> int:
    out = 0
    for i in range(n):
        out = plus(out, i)
    return out


if __name__ == "__main__":
    print(plus(2, 3), total(10), plus(a=1, b=-5))
    print(least() - 1, half(3.0), half(0.5), flip(True), flip(False))
    next_number(1)
    print(next_number(1) + next_number(1))
    big = 2 ** 40
    for i in range(3):
        big = big * big
        try:
            print(plus(big, 1))
        except OverflowError as e:
            print("refused:", e)
    print(plus(9223372036854775807, 1))
'''


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """A folder with the library, shared and static."""
    folder = tmp_path_factory.mktemp("lib")
    c = folder / "mathlib.c"
    c.write_text(LIBRARY)
    if cbuild._is_msvc():
        env = cbuild.msvc_env()
        cl = cbuild._msvc_cl(env)
        runs = [[cl, "/nologo", "/c", str(c), "/Fo" + str(folder / "mathlib.obj")],
                [cl, "/nologo", "/LD", str(c), "/Fo" + str(folder / "dll.obj"), "/Fe" + str(folder / "mathlib.dll"), "/link",
                 "/IMPLIB:" + str(folder / "import.lib")]]
        for run in runs:
            subprocess.run(run, check=True, env=env, cwd=folder)
        return folder
    cc = cbuild.compiler()
    subprocess.run([*cc, "-c", "-fPIC", str(c), "-o", str(folder / "mathlib.o")], check=True)
    subprocess.run(["ar", "rcs", str(folder / "libmathlib.a"), str(folder / "mathlib.o")], check=True)
    subprocess.run([*cc, "-shared", "-fPIC", str(c), "-o", str(folder / extern.file_name("mathlib"))], check=True)
    return folder


def given(folder: Path) -> list[str]:
    return [str(folder / "mathlib.obj")] if sys.platform == "win32" else [str(folder / "libmathlib.a")]


def cpython(program: Path, folder: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": str(MAIN_PY)}
    env.pop(extern.VARIABLE, None)
    if folder is not None:
        env[extern.VARIABLE] = str(folder)
    return subprocess.run([sys.executable, str(program)], capture_output=True, text=True, env=env)


def write(tmp_path: Path, text: str, name: str = "prog.py") -> Path:
    path = tmp_path / name
    path.write_text(text)
    return path


def test_the_same_text_prints_the_same(tmp_path, built):
    program = write(tmp_path, PROGRAM)
    want = cpython(program, built)
    assert want.returncode == 0, want.stderr
    assert want.stdout.splitlines()[:3] == ["5 45 -4", "-9223372036854775809 1.5 0.25 False True", "5"]
    assert "refused: the argument `a` of `plus` does not fit in 64 bits" in want.stdout
    exe = aot.build(program, tmp_path / "prog", link_libs=given(built))
    got = subprocess.run([str(exe)], capture_output=True, text=True)
    assert (got.returncode, got.stdout) == (0, want.stdout), got.stderr


def test_a_call_is_not_removed_or_moved(tmp_path, built):
    """`next_number` has an effect that the compiler cannot see; an unused result is a call all the same."""
    c = aot.generate(write(tmp_path, PROGRAM))
    assert "extern int64_t tpn_next_number(int64_t) __asm__" in c and "ctypes" not in c
    made = [line for line in c.splitlines() if line.startswith("static ") and " tpn_" in line]
    assert len(made) == len(set(made)) == 5         # (`plus` is compiled in two forms: MSVC takes one definition)


def test_a_name_of_the_generated_code(tmp_path, built):
    names = {"rc": "", "out": "x: int", "t0": "x: int"}
    text = 'from typedpython import extern\nlib = extern.library("mathlib")\n'
    for n, p in names.items():
        text += f'\n\n@lib.function("{n}")\ndef f_{n}({p}) -> int: ...\n'
    program = write(tmp_path, text + '\n\nif __name__ == "__main__":\n    print(f_rc(), f_out(f_t0(1)), f_out(1) + f_rc())\n')
    exe = aot.build(program, tmp_path / "prog", link_libs=given(built))
    assert subprocess.run([str(exe)], capture_output=True, text=True).stdout == "11 4 13\n" == cpython(program, built).stdout


@pytest.mark.skipif(sys.platform == "win32", reason="MSVC cannot rename a symbol")
def test_a_name_of_a_c_header(tmp_path):
    """Declared with other types than the header's: another name to the compiler, the same one to the linker."""
    program = write(tmp_path, HEAD + '@lib.function("abs")\ndef f(x: float) -> float: ...\n\n\n@lib.function("sqrt")\n'
                                     'def g(x: int) -> int: ...\n\n\nif __name__ == "__main__":\n    print(1)\n    if len("a") > 1:\n'
                                     '        print(f(1.0), g(1))\n')
    (tmp_path / "m.c").write_text("int unused_m;\n")
    subprocess.run([*cbuild.compiler(), "-c", str(tmp_path / "m.c"), "-o", str(tmp_path / "m.o")], check=True)
    exe = aot.build(program, tmp_path / "prog", link_libs=[str(tmp_path / "m.o")])
    assert subprocess.run([str(exe)], capture_output=True, text=True).stdout == "1\n"


def test_a_program_of_two_modules(tmp_path, built):
    write(tmp_path, 'from typedpython import extern\nlib = extern.library("mathlib")\n\n\n@lib.function("add")\n'
                    'def add(a: int, b: int) -> int: ...\n', "native.py")
    program = write(tmp_path, 'from native import add\n\nif __name__ == "__main__":\n    print(add(20, 22))\n')
    exe = aot.build(program, tmp_path / "prog", link_libs=given(built))
    assert subprocess.run([str(exe)], capture_output=True, text=True).stdout == "42\n" == cpython(program, built).stdout


def test_a_missing_library_is_named_at_the_first_call(tmp_path, built, capsys):
    program = write(tmp_path, PROGRAM)
    run = cpython(program)
    assert run.returncode == 1
    assert f"ImportError: extern library 'mathlib' not found; searched: {tmp_path.resolve() / extern.file_name('mathlib')}" in run.stderr
    quiet = write(tmp_path, PROGRAM[:PROGRAM.index("if __name__")], "quiet.py")
    assert cpython(quiet).returncode == 0           # an import alone loads nothing
    assert main(["aot-build", str(program), "-o", str(tmp_path / "prog")]) == 1
    assert "aot/extern-library: the library `mathlib` has no link input" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform == "win32", reason="the fixture builds an object there")
def test_the_command_line(tmp_path, built, capsys):
    program, out = write(tmp_path, PROGRAM), tmp_path / "prog"
    start = ["aot-build", str(program), "-o", str(out)]
    assert main([*start, "--link-lib", "mathlib", "-L", str(tmp_path), "-L", str(built)]) == 0     # the static one, beside a shared one
    assert subprocess.run([str(out)], capture_output=True).returncode == 0
    capsys.readouterr()
    for wrong, why in ((["--link-lib", str(built / extern.file_name("mathlib"))], "is a shared library"),
                       (["--link-lib", str(tmp_path / "libmathlib.a")], "does not exist"),
                       (["--link-lib", "mathlib", "-L", str(tmp_path)], "is in none of the folders"),
                       (["--link-lib", "mathlib"], "none was given")):
        assert main([*start, *wrong]) == 1
        assert why in capsys.readouterr().err


HEAD = 'from typedpython import extern\nlib = extern.library("m")\n\n\n'
END = '\n\nif __name__ == "__main__":\n    print(1)\n'


@pytest.mark.parametrize(("text", "rule"), [
    ('@lib.function("f")\ndef f(a: int) -> int:\n    return a\n', "aot/extern-stub"),
    ('@lib.function("f")\ndef f(a: int = 1) -> int: ...\n', "aot/extern-stub"),
    ('@lib.function("f")\ndef f(a: dict[str, int]) -> int: ...\n', "aot/extern-type"),
    ('@lib.function("f")\ndef f(a: int) -> int | None: ...\n', "aot/extern-type"),
    ('@lib.function("f")\ndef f(a) -> int: ...\n', "aot/extern-type"),
    ('NAME = "f"\n\n\n@lib.function(NAME)\ndef f(a: int) -> int: ...\n', "aot/extern-dynamic"),
    ('@lib.function("f", fallible=True)\ndef f(a: int) -> int: ...\n', "aot/extern-dynamic"),
    ('@lib.function("a b")\ndef f(a: int) -> int: ...\n', "aot/extern-symbol"),
    ('@lib.function("int")\ndef f(a: int) -> int: ...\n', "aot/extern-symbol"),
    ('@lib.function("tpa_raise")\ndef f(a: int) -> int: ...\n', "aot/extern-symbol"),
    ('@lib.function("f")\ndef f(a: int) -> int: ...\n\n\n@lib.function("f")\ndef g(a: float) -> int: ...\n', "aot/extern-symbol"),
    ('def f(a: int) -> int:\n    return __tp_extern("f", a)\n', "aot/reserved"),
])
def test_what_is_refused(tmp_path, text, rule):
    with pytest.raises(aot.AotError) as e:
        aot.generate(write(tmp_path, HEAD + text + END))
    assert rule in {f.rule for f in e.value.findings}, e.value.findings
    line = next(f.line for f in e.value.findings if f.rule == rule)
    assert (HEAD + text).splitlines()[line - 1].strip()         # a line of the user's file, not a blank one


def test_the_check_says_what_a_build_says(tmp_path, capsys):
    """In a process of its own as well: `aot-check` imports the modules in another order than `aot-build`."""
    good = write(tmp_path, PROGRAM)
    run = subprocess.run([sys.executable, "-m", "typedpython", "aot-check", str(good)], capture_output=True, text=True,
                         env={**os.environ, "PYTHONPATH": str(MAIN_PY)})
    assert "error" not in run.stdout + run.stderr and run.returncode == 0, run.stdout + run.stderr
    write(tmp_path, HEAD + '@lib.function("f")\ndef f(a: int) -> int: ...\n', "native.py")
    two = write(tmp_path, 'from native import f\n\nif __name__ == "__main__":\n    print(f(1))\n', "two.py")
    assert main(["aot-check", str(two)]) == 0, capsys.readouterr().out
    bad = write(tmp_path, HEAD + '@lib.function("f")\ndef f(a: str) -> int: ...\n' + END, "bad.py")
    assert main(["aot-check", str(bad)]) == 1
    assert "bad.py:6: error aot/extern-type" in capsys.readouterr().out


def test_threads_need_a_library_that_allows_them(tmp_path):
    text = ('import threading\n' + HEAD + '@lib.function("f")\ndef f(a: int) -> int: ...\n\n\ndef work() -> None:\n    print(f(1))\n\n\n'
            'if __name__ == "__main__":\n    t = threading.Thread(target=work)\n    t.start()\n    t.join()\n')
    with pytest.raises(aot.AotError) as e:
        aot.generate(write(tmp_path, text))
    assert {f.rule for f in e.value.findings} == {"aot/extern-thread"}
    aot.generate(write(tmp_path, text.replace('library("m")', 'library("m", thread_safe=True)')))


def test_a_library_cannot_call_one_yet(tmp_path):
    with pytest.raises(aot.AotError) as e:
        aot.generate_library(write(tmp_path, HEAD + '@lib.function("f")\ndef f(a: int) -> int: ...\n'), exports=["f"], prefix="p")
    assert "aot/extern-library" in {f.rule for f in e.value.findings}


def test_cpython_refuses_what_aot_refuses(tmp_path, built, monkeypatch):
    monkeypatch.setenv(extern.VARIABLE, str(built))
    lib = extern.library("mathlib")

    @lib.function("add")
    def add(a: int, b: str) -> int: ...

    @lib.function("nothing")
    def nothing() -> int: ...

    @lib.function("add")
    def right(a: int, b: int) -> int: ...

    for declared in (lambda a, b=1: 0, lambda *, a: 0, lambda *a: 0, lambda **a: 0, lambda a, /: 0):
        with pytest.raises(TypeError, match="takes plain parameters without defaults"):
            lib.function("add")(declared)
    assert lib._calls is extern.library("mathlib")._calls           # two modules, one library: one lock
    with pytest.raises(TypeError, match="of type `str`"):
        add(1, "2")
    with pytest.raises(ImportError, match="has no symbol 'nothing'"):
        nothing()
    for wrong in (lambda: right(1), lambda: right(1, 2, 3), lambda: right(1, c=2)):
        with pytest.raises(TypeError, match="right"):
            wrong()
    with pytest.raises(OverflowError, match="`b` of `right`"):
        right(1, 2**63)
    assert right(1, b=2) == 3 and right.__name__ == "right"


def test_one_thread_at_a_time(built, monkeypatch):
    import threading

    monkeypatch.setenv(extern.VARIABLE, str(built))
    inside, most = [], []

    class Lock:
        def __enter__(self):
            inside.append(1)

        def __exit__(self, *_):
            most.append(len(inside))
            inside.pop()

    safe, plain = extern.library("mathlib", thread_safe=True), extern.library("mathlib")
    assert isinstance(plain._calls, type(threading.RLock())) and not isinstance(safe._calls, type(threading.RLock()))
    plain._calls = Lock()

    @plain.function("add")
    def add(a: int, b: int) -> int: ...

    assert add(1, 1) == 2 and most == [1]


def test_link_inputs_by_object(tmp_path):
    (tmp_path / "x.o").touch()
    assert aotextern.link_inputs(["any"], [str(tmp_path / "x.o")], []) == [str((tmp_path / "x.o").resolve())]
