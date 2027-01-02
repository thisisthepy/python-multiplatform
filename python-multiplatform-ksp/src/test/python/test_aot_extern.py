"""Functions of a native library (issue #443, docs/design/typedpython-aot-native-library.md, steps 1 to 4): the same text runs in CPython
through `ctypes` and as an AOT executable, and both print the same. SPEC N-17."""
from __future__ import annotations

import concurrent.futures
import copy
import ctypes
import os
import pickle
import struct
import subprocess
import sys
from pathlib import Path

import pytest

from typedpython import aot, aotlink, cbuild, extern
from typedpython.__main__ import main
from typedpython.aot import cc

MAIN_PY = Path(extern.__file__).parents[1]

LIBRARY = r"""
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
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

/* memory that goes out is counted, and comes back through mathlib_free */
static int64_t out_now;
static void *give(const void *p, int64_t bytes) {
    void *m = malloc(bytes > 0 ? (size_t)bytes : 1);
    if (bytes > 0) memcpy(m, p, (size_t)bytes);
    out_now += 1;
    return m;
}
API void mathlib_free(void *p) { out_now -= 1; free(p); }
API int64_t lent(void) { return out_now; }
API void twice(const char *s, int64_t n, char **out, int64_t *m) {
    char *b = (char *)malloc((size_t)(2 * n + 1));
    memcpy(b, s, (size_t)n);
    memcpy(b + n, s, (size_t)n);
    *out = (char *)give(b, 2 * n);
    *m = 2 * n;
    free(b);
}
API int64_t length(const char *s, int64_t n) { return s == NULL ? -1 : n; }
API int64_t places(const int64_t *p, int64_t n, const double *q, int64_t m) { return p == NULL || q == NULL ? -1 : n + m; }
API void wrong(int64_t what, char **out, int64_t *m) {
    if (what == 0) { *out = (char *)give("a\xff" "b", 3); *m = 3; }
    if (what == 1) { *out = NULL; *m = 5; }
    if (what == 2) { *out = (char *)give("x", 1); *m = -1; }
    if (what == 3) { *out = NULL; *m = 0; }
}
static const unsigned char *kept;
API int64_t keep(const void *p, int64_t n, int64_t by) { kept = (const unsigned char *)p; return n * by + ((intptr_t)p % 4096 == 0); }
API int64_t at(int64_t i) { return kept[i]; }
API int64_t total(const int64_t *p, int64_t n) {
    uint64_t t = 0;
    for (int64_t i = 0; i < n; i++) t += (uint64_t)p[i];
    return (int64_t)t;
}
API void evens(int64_t n, int64_t **out, int64_t *m) {
    int64_t *b = (int64_t *)malloc((size_t)(8 * n + 8));
    for (int64_t i = 0; i < n; i++) b[i] = 2 * i;
    if (n > 0) b[n - 1] = INT64_MAX;
    *out = (int64_t *)give(b, 8 * n);
    *m = n;
    free(b);
}
API void scaled(const double *p, int64_t n, double by, double **out, int64_t *m) {
    double *b = (double *)malloc((size_t)(8 * n + 8));
    for (int64_t i = 0; i < n; i++) b[i] = p[i] * by;
    *out = (double *)give(b, 8 * n);
    *m = n;
    free(b);
}

/* functions that fail, and the error they leave */
static const char *failed_class, *failed_message;
static int32_t fail(const char *c, const char *m) { failed_class = c; failed_message = m; return -1; }
API int32_t mathlib_last_error(const char **c, const char **m) {
    *c = failed_class;
    *m = failed_message;
    return failed_class == NULL;
}
API int32_t checked(int64_t x, int64_t *out) {
    static const char *const names[] = {"ValueError", "KeyError", "ZeroDivisionError", "OSError", "ValueError", "OSError"};
    static const char *const texts[] = {"no model at 'x'", "it's \xea\xb0\x80", "", "disk", NULL, NULL};
    *out = 77;                  /* must not be read after a failure */
    if (x == 6) return fail(NULL, "nobody");
    if (x == 7) return fail("ValueError", "\xff");
    if (x >= 0 && x < 6) return fail(names[x], texts[x]);
    *out = -x;
    return 0;
}
API int32_t root(double x, double *out) { if (x < 0) return fail("ValueError", "negative"); *out = x / 4; return 0; }
API int32_t even(int64_t x, uint8_t *out) { if (x < 0) return fail("ValueError", "negative"); *out = x % 2 ? 0 : 8; return 0; }
API int32_t name_of(int64_t x, char **out, int64_t *m) {
    if (x < 0) return fail("IndexError", "no name");
    *out = (char *)give("name", 4);
    *m = 4;
    return 0;
}
API int32_t upto(int64_t n, int64_t **out, int64_t *m) {
    if (n < 0) return fail("OSError", "no list");
    evens(n, out, m);
    return 0;
}

/* an object of the library: a counter, and how many of them there are */
typedef struct { int64_t at, step; } counter;
static int64_t counters, given_back;
API int32_t counter_open(int64_t step, void **out) {
    if (step < 0) return fail("ValueError", "a negative step");
    if (step == 99) { *out = NULL; return 0; }
    counter *c = (counter *)malloc(sizeof *c);
    c->at = 0;
    c->step = step;
    counters += 1;
    *out = c;
    return 0;
}
API void *counter_copy(const void *p) {
    void *c;
    counter_open(((const counter *)p)->step, &c);
    ((counter *)c)->at = ((const counter *)p)->at;
    return c;
}
API int64_t counter_next(void *p) { counter *c = (counter *)p; c->at += c->step; return c->at; }
API int64_t counter_sum(void *p, const int64_t *xs, int64_t n, void *q) {
    int64_t t = 0;
    for (int64_t i = 0; i < n; i++) t += xs[i] * ((counter *)p)->step;
    return t + ((counter *)q)->at;
}
API int32_t counter_set(void *p, int64_t at) { if (at < 0) return fail("ValueError", "negative"); ((counter *)p)->at = at; return 0; }
API void counter_reset(void *p) { ((counter *)p)->at = 0; }
API void counter_free(void *p) { counters -= 1; given_back += 1; memset(p, 0x55, sizeof(counter)); free(p); }
/* counts the calls that found another one inside */
static volatile int64_t inside, clashes;
API int64_t alone(int64_t rounds) {
    if (inside != 0) clashes += 1;
    inside = 1;
    for (volatile int64_t i = 0; i < rounds; i++) { if (inside != 1) clashes += 1; }
    inside = 0;
    return rounds;
}
API int64_t clashed(void) { return clashes; }
API int64_t counters_now(void) { return counters * 1000 + given_back; }
"""

HANDLES = r'''"""objects of a native library"""
from typedpython import extern

lib = extern.library("mathlib")


@lib.handle(release="counter_free")
class Counter:
    """counts"""
    ...


@lib.function("counter_open", fallible=True, raises=(ValueError,))
def counter(step: int) -> Counter: ...


@lib.function("counter_copy")
def copy(c: Counter) -> "Counter": ...


@lib.function("counter_next")
def following(c: Counter) -> int: ...


@lib.function("counter_sum")
def weighted(c: Counter, xs: list[int], other: Counter) -> int: ...


@lib.function("counter_set", fallible=True, raises=(ValueError,))
def put(c: Counter, at: int) -> None: ...


@lib.function("counter_reset")
def reset(c: Counter) -> None: ...


@lib.function("counters_now")
def now() -> int: ...


class Holder:
    __slots__ = ("c",)
    c: Counter

    def __init__(self, c: Counter) -> None:
        self.c = c


def one() -> None:
    c = counter(3)
    print(following(c), following(c), now())
    d = copy(c)
    reset(c)
    xs = [1, 2, 3]
    print(following(c), following(d), weighted(c, xs, d), now())
    put(d, 50)
    print(following(d))
    try:
        put(d, -1)
    except ValueError as e:
        print("refused:", e, following(d))
    try:
        put(d, 2 ** 70)
    except OverflowError as e:
        print("refused:", e)


def several() -> None:
    held: list[Counter] = []
    for i in range(4):
        held.append(counter(i))
    for c in held:
        print(following(c))
    h = Holder(counter(7))
    print(following(h.c), now())


def closed() -> None:
    with counter(5) as c:
        print(following(c), now())
    print(now())
    try:
        print(following(c))
    except ValueError as e:
        print("refused:", e)
    try:
        with counter(6) as c:
            print(following(c))
            raise KeyError("inside")
    except KeyError:
        print("out", now())


def refused() -> None:
    steps = [-1, 99]
    for step in steps:
        try:
            c = counter(step)
            print(following(c))
        except ValueError as e:
            print("refused:", e)
        except RuntimeError as e:
            print("refused:", e)


if __name__ == "__main__":
    one()
    print(now())
    several()
    print(now())
    closed()
    print(now())
    refused()
    print(now())
'''

ERRORS = r'''"""the errors of a native library"""
from typedpython import extern

lib = extern.library("mathlib")


@lib.function("checked", fallible=True, raises=(ValueError, KeyError, ZeroDivisionError))
def checked(x: int) -> int: ...


@lib.function("root", fallible=True, raises=(ValueError,))
def root(x: float) -> float: ...


@lib.function("even", fallible=True, raises=(ValueError,))
def even(x: int) -> bool: ...


@lib.function("name_of", fallible=True, raises=(IndexError,))
def name_of(x: int) -> str: ...


@lib.function("upto", fallible=True)
def upto(n: int) -> list[int]: ...


@lib.function("lent")
def lent() -> int: ...


def total(n: int) -> int:
    t = 0
    for i in range(n):
        try:
            t += checked(-i)
        except ValueError:
            t += 1000
    return t


if __name__ == "__main__":
    print(checked(-5), root(1.0), even(2), even(3), name_of(1), total(4))
    xs = upto(3)
    print(xs)
    for x in range(8):
        try:
            print(checked(x))
        except ValueError as e:
            print("ValueError", e, repr(e))
        except LookupError as e:
            print("LookupError", e, repr(e))
        except ZeroDivisionError as e:
            print("ZeroDivisionError", e, repr(e))
        except RuntimeError as e:
            print("RuntimeError", e, repr(e))
    for x in range(-1, 1):
        try:
            print(root(float(x)), even(x))
        except ValueError as e:
            print("refused:", e)
        try:
            print(name_of(x))
        except IndexError as e:
            print("refused:", e)
        try:
            ys = upto(x)
            print(len(ys))
        except RuntimeError as e:
            print("refused:", e)
    print(lent())
    print(name_of(-1))
'''

MEMORY = r'''"""str, bytes and lists to and from a native library"""
import sys
from typedpython import extern

lib = extern.library("mathlib")


@lib.function("twice")
def twice(s: str) -> str: ...


@lib.function("length")
def length(s: str) -> int: ...


@lib.function("wrong")
def wrong(what: int) -> str: ...


@lib.function("total")
def total(xs: list[int]) -> int: ...


@lib.function("evens")
def evens(n: int) -> list[int]: ...


@lib.function("scaled")
def scaled(xs: list[float], by: float) -> list[float]: ...


@lib.function("lent")
def lent() -> int: ...


def grow(n: int) -> int:
    xs = evens(n)
    for i in range(4):
        xs.append(2 ** 62 + i)
    xs[0] = -7
    print(xs)
    first = xs[:n]
    return total(first)


if __name__ == "__main__":
    print(twice("ab"), twice(""), len(twice("\u00e9\u6f22\U0001f600 \x00.")), repr(twice("\u00e9\u6f22\U0001f600\x00")))
    print(length(""), length("\u00e9"), length("a\x00b"))
    for what in range(4):
        try:
            print(repr(wrong(what)))
        except UnicodeDecodeError as e:
            print("decode:", e)
        except RuntimeError as e:
            print("broken:", e)
    try:
        print(twice(chr(0xD800)))
    except UnicodeEncodeError as e:
        print("encode:", e)
    ys = evens(5)
    none = evens(0)
    print(ys, len(ys), total(ys), total(none), none)
    print(ys[4] + 1, grow(3))
    big = [1, 2, 3]
    big[1] = 2 ** 70
    try:
        print(total(big))
    except OverflowError as e:
        print("refused:", e)
    big[1] = 5
    fs, no = [1.5, -2.0], [0.0] * 0
    twos, nothing = scaled(fs, 2.0), scaled(no, 1.0)
    print(total(big), twos[0], twos[1], len(nothing))
    print(lent())
'''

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


def test_strings_and_lists(tmp_path, built):
    program = write(tmp_path, MEMORY)
    want = cpython(program, built)
    assert want.returncode == 0, want.stderr
    lines = want.stdout.splitlines()
    assert lines[0].startswith("abab  12 ") and lines[1] == "0 2 3"
    assert lines[2] == "decode: 'utf-8' codec can't decode byte 0xff in position 1: invalid start byte"
    assert lines[3] == lines[4] == "broken: the library gave `wrong` a length or a pointer that is none" and lines[5] == "''"
    assert "refused: element 1 of the list argument `xs` of `total` does not fit in 64 bits" in lines
    assert lines[-1] == "0"                         # all memory of the library went back to it, after an error too
    exe = aot.build(program, tmp_path / "prog", link_libs=given(built))
    got = subprocess.run([str(exe)], capture_output=True)
    assert (got.returncode, got.stdout.decode().replace("\r\n", "\n")) == (0, want.stdout), got.stderr


EMPTY = '''from typedpython import extern

lib = extern.library("mathlib")


@lib.function("places")
def places(xs: list[int], ys: list[float]) -> int: ...


@lib.function("evens")
def evens(n: int) -> list[int]: ...


@lib.function("scaled")
def scaled(xs: list[float], by: float) -> list[float]: ...


def main() -> None:
    xs = [1, 2]
    ys = [1.5]
    print(places(xs, ys))
    xs.clear()
    del ys[0]
    print(places(xs, ys))
    big = [2 ** 70]
    big.clear()
    some = [1.5, 2.5]
    part = some[1:1]
    print(places(big, part))
    made = evens(0)
    scale = scaled(ys, 2.0)
    print(places(made, scale))


if __name__ == "__main__":
    main()
'''


def test_an_empty_list_has_a_place(tmp_path, built):
    """A library that takes a null pointer for an error sees none, in both."""
    program = write(tmp_path, EMPTY)
    want = cpython(program, built)
    assert (want.returncode, want.stdout.split()) == (0, ["3", "0", "0", "0"]), want.stderr
    got = subprocess.run([str(aot.build(program, tmp_path / "prog", link_libs=given(built)))], capture_output=True, text=True)
    assert (got.returncode, got.stdout) == (0, want.stdout), got.stderr


def test_a_handle_that_outlives_the_program(tmp_path, built):
    """In CPython a variable of the module may hold one until nothing can be imported any more."""
    text = HANDLES[:HANDLES.index("def one() -> None:")] + "KEPT = counter(3)\nprint(now())\n"
    got = cpython(write(tmp_path, text), built)
    assert (got.returncode, got.stdout, got.stderr) == (0, "1000\n", "")


def test_errors_of_the_library(tmp_path, built):
    program = write(tmp_path, ERRORS)
    want = cpython(program, built)
    lines = want.stdout.splitlines()
    assert lines[:2] == ["5 0.25 True False name 1006", "[0, 2, 9223372036854775807]"], want.stderr
    assert lines[2:6] == ["""ValueError no model at 'x' ValueError("no model at 'x'")""", """LookupError "it's \uac00" KeyError("it's \uac00")""",
                          "ZeroDivisionError  ZeroDivisionError('')", "RuntimeError OSError: disk RuntimeError('OSError: disk')"]
    assert lines[6:9] == ["ValueError  ValueError('')", "RuntimeError OSError:  RuntimeError('OSError: ')",
                          "RuntimeError the library of `checked` failed without an error "
                          "RuntimeError('the library of `checked` failed without an error')"]
    assert lines[9].startswith("ValueError 'utf-8' codec can't decode byte 0xff")
    assert lines[-4:] == ["0.0 True", "name", "0", "0"] and want.stderr.splitlines()[-1] == "IndexError: no name"
    exe = aot.build(program, tmp_path / "prog", link_libs=given(built))
    got = subprocess.run([str(exe)], capture_output=True, text=True, encoding="utf-8")
    assert (got.returncode, got.stdout) == (want.returncode, want.stdout), got.stderr
    assert got.stderr.splitlines()[-1] == "IndexError: no name"


def test_handles(tmp_path, built):
    program = write(tmp_path, HANDLES)
    want = cpython(program, built)
    assert want.returncode == 0, want.stderr
    lines = want.stdout.splitlines()
    assert lines[:2] == ["3 6 1000", "3 9 27 2000"] and "refused: the `Counter` was given back to its library" in lines
    assert "refused: the library gave `counter` a length or a pointer that is none" in lines and lines[-1] == "9"
    exe = aot.build(program, tmp_path / "prog", link_libs=given(built))
    got = subprocess.run([str(exe)], capture_output=True, text=True)
    assert (got.returncode, got.stdout) == (0, want.stdout), got.stderr


def test_handles_of_another_module(tmp_path, built):
    write(tmp_path, HANDLES.split('if __name__')[0], "native.py")
    text = ('from native import Counter, counter, following, now\n\n\ndef use(c: Counter) -> int:\n    return following(c)\n\n\n'
            'def main() -> None:\n    with counter(2) as c:\n        print(use(c), use(c))\n    print(now())\n'
            '    try:\n        print(use(c))\n    except ValueError as e:\n        print(e)\n\n\nif __name__ == "__main__":\n    main()\n')
    program = write(tmp_path, text)
    want = cpython(program, built)
    assert want.stdout.splitlines() == ["2 4", "1", "the `Counter` was given back to its library"], want.stderr
    exe = aot.build(program, tmp_path / "prog", link_libs=given(built))
    assert subprocess.run([str(exe)], capture_output=True, text=True).stdout == want.stdout
    write(tmp_path, text.replace("use(c), use(c)", "use(Counter(5))"), "bad.py")
    with pytest.raises(aot.AotError) as e:
        aot.generate(tmp_path / "bad.py")
    assert "aot/extern-handle" in {f.rule for f in e.value.findings}, e.value.findings


def test_bytes(tmp_path, built):
    program = write(tmp_path, MEMORY[:MEMORY.index("if __name__")].replace(
        "def twice(s: str) -> str", "def twice_bytes(s: bytes) -> bytes") + 'if __name__ == "__main__":\n'
        '    b = twice_bytes(bytes([0, 255, 10]))\n    print(b, len(b), twice_bytes(b""), lent())\n')
    want = cpython(program, built)
    assert want.stdout == "b'\\x00\\xff\\n\\x00\\xff\\n' 6 b'' 0\n", want.stderr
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


def test_a_library_and_the_collector_in_one_build(tmp_path, built, capsys):
    """`--link-lib` and `--allow-collector` together: two rings of two objects each round, and a call of the library."""
    text = ('from typedpython import extern\n\nlib = extern.library("mathlib")\n\n\n@lib.function("add")\n'
            'def add(a: int, b: int) -> int: ...\n\n\nclass Node:\n    __slots__ = ("v", "next")\n    v: int\n    next: "Node | None"\n\n'
            '    def __init__(self, v: int) -> None:\n        self.v = v\n        self.next = None\n\n\n'
            'def ring(v: int) -> int:\n    a = Node(v)\n    b = Node(add(v, 1))\n    a.next = b\n    b.next = a\n    return add(a.v, b.v)\n\n\n'
            'if __name__ == "__main__":\n    t = 0\n    for i in range(2000):\n        t = add(t, ring(i))\n    print(t)\n')
    program, out = write(tmp_path, text), tmp_path / "prog"
    start = ["aot-build", str(program), "-o", str(out), "--link-lib", given(built)[0]]
    assert main(start) == 1 and "aot/cycle-possible" in capsys.readouterr().err
    assert main([*start, "--allow-collector", "prog"]) == 0, capsys.readouterr().err
    want = cpython(program, built)
    assert want.stdout == "4000000\n", want.stderr
    assert subprocess.run([str(out)], capture_output=True, text=True).stdout == want.stdout


HEAD = 'from typedpython import extern\nlib = extern.library("m")\n\n\n'
END = '\n\nif __name__ == "__main__":\n    print(1)\n'


@pytest.mark.parametrize(("text", "rule"), [
    ('@lib.function("f")\ndef f(a: int) -> int:\n    return a\n', "aot/extern-stub"),
    ('@lib.function("f")\ndef f(a: int = 1) -> int: ...\n', "aot/extern-stub"),
    ('@lib.function("f")\ndef f(a: dict[str, int]) -> int: ...\n', "aot/extern-type"),
    ('@lib.function("f")\ndef f(a: int) -> int | None: ...\n', "aot/extern-type"),
    ('@lib.function("f")\ndef f(a: list[str]) -> int: ...\n', "aot/extern-type"),
    ('@lib.function("m_free")\ndef f(a: int) -> int: ...\n', "aot/extern-symbol"),
    ('@lib.function("f")\ndef f(a) -> int: ...\n', "aot/extern-type"),
    ('NAME = "f"\n\n\n@lib.function(NAME)\ndef f(a: int) -> int: ...\n', "aot/extern-dynamic"),
    ('YES = True\n\n\n@lib.function("f", fallible=YES)\ndef f(a: int) -> int: ...\n', "aot/extern-dynamic"),
    ('@lib.function("f", fallible=True, raises=ValueError)\ndef f(a: int) -> int: ...\n', "aot/extern-dynamic"),
    ('@lib.function("f", raises=(ValueError,))\ndef f(a: int) -> int: ...\n', "aot/extern-raises"),
    ('@lib.function("f", fallible=True, raises=(OSError,))\ndef f(a: int) -> int: ...\n', "aot/extern-raises"),
    ('@lib.function("m_last_error")\ndef f(a: int) -> int: ...\n', "aot/extern-symbol"),
    ('@lib.function("a b")\ndef f(a: int) -> int: ...\n', "aot/extern-symbol"),
    ('@lib.function("int")\ndef f(a: int) -> int: ...\n', "aot/extern-symbol"),
    ('@lib.function("tpa_raise")\ndef f(a: int) -> int: ...\n', "aot/extern-symbol"),
    ('@lib.function("f")\ndef f(a: int) -> int: ...\n\n\n@lib.function("f")\ndef g(a: float) -> int: ...\n', "aot/extern-symbol"),
    ('def f(a: int) -> int:\n    return __tp_extern("f", a)\n', "aot/reserved"),
    ('@lib.handle(release="c d")\nclass C: ...\n', "aot/extern-symbol"),
    ('@lib.handle("free_it")\nclass C: ...\n', "aot/extern-dynamic"),
    ('@lib.handle(release="free_it")\nclass C:\n    x: int\n', "aot/extern-handle"),
    ('@lib.handle(release="free_it")\nclass C(Exception): ...\n', "aot/extern-handle"),
    ('@lib.handle(release="free_it")\nclass C: ...\n\n\ndef f() -> None:\n    c = C()\n', "aot/extern-handle"),
    ('@lib.handle(release="free_it")\nclass C: ...\n\n\n@lib.function("f")\ndef f(c: C | None) -> int: ...\n', "aot/extern-type"),
    ('class C:\n    pass\n\n\n@lib.function("f")\ndef f(c: C) -> int: ...\n', "aot/extern-type"),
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
    bad = write(tmp_path, HEAD + '@lib.function("f")\ndef f(a: list[str]) -> int: ...\n' + END, "bad.py")
    assert main(["aot-check", str(bad)]) == 1
    assert "bad.py:6: error aot/extern-type" in capsys.readouterr().out


THREADS = '''"""threads, a library that one of them at a time may call, and a list that one of them makes longer"""
import threading

from typedpython import extern

lib = extern.library("mathlib")


@lib.handle(release="counter_free")
class Counter: ...


@lib.function("counter_open", fallible=True, raises=(ValueError,))
def counter(step: int) -> Counter: ...


@lib.function("counter_next")
def following(c: Counter) -> int: ...


@lib.function("alone")
def alone(rounds: int) -> int: ...


@lib.function("clashed")
def clashed() -> int: ...


@lib.function("total")
def total(xs: list[int]) -> int: ...


@lib.function("counters_now")
def now() -> int: ...


def longer(xs: list[int], n: int) -> None:
    for i in range(n):
        xs.append(0)


def work(xs: list[int], n: int) -> None:
    for i in range(n):
        alone(2000)
        if total(xs) != 6:
            print("the list was read while it changed")
        c = counter(2)
        following(c)
        if following(c) != 4:
            print("another thread's counter")
        try:
            c = counter(-1)
        except ValueError as e:
            if str(e) != "a negative step":
                print("another error", e)


def main() -> None:
    xs = [1, 2, 3]
    a = threading.Thread(target=work, args=(xs, 150))
    b = threading.Thread(target=work, args=(xs, 150))
    c = threading.Thread(target=longer, args=(xs, 3000))
    a.start()
    b.start()
    c.start()
    work(xs, 150)
    a.join()
    b.join()
    c.join()
    print(len(xs), clashed(), now())


if __name__ == "__main__":
    main()
'''


def test_threads(tmp_path, built):
    program = write(tmp_path, THREADS)
    want = cpython(program, built)
    assert want.stdout == "3003 0 450\n", want.stderr
    exe = aot.build(program, tmp_path / "prog", link_libs=given(built))
    for _ in range(5):
        got = subprocess.run([str(exe)], capture_output=True, text=True)
        assert (got.returncode, got.stdout) == (0, want.stdout), got.stderr
    c = aot.generate(program)
    assert c.count("static tpa_lock *tpnl_") == 1
    c = aot.generate(write(tmp_path, THREADS.replace('("mathlib")', '("mathlib", thread_safe=True)'), "safe.py"))
    assert "tpnl_" not in c


INSIDE = """from typedpython import extern

lib = extern.library("mathlib", thread_safe=True)


@lib.handle(release="counter_free")
class Counter: ...


@lib.function("counter_open", fallible=True, raises=(ValueError,))
def counter(step: int) -> Counter: ...


@lib.function("counter_next")
def following(c: Counter) -> int: ...


@lib.function("add")
def add(a: int, b: int) -> int: ...


@lib.function("total")
def total(xs: list[int]) -> int: ...


@lib.function("twice")
def twice(s: str) -> str: ...


@lib.function("counters_now")
def alive() -> int: ...


def steps(step: int, n: int) -> int:
    with counter(step) as c:
        last = 0
        for _ in range(n):
            last = following(c)
    return add(last, len(twice("ab")))


def squares(n: int) -> int:
    xs = [0] * n
    for i in range(n):
        xs[i] = i * i
    return total(xs)


def unused(n: int) -> int:
    return n
"""


def test_a_library_that_calls_one(tmp_path, built, capsys):
    """The functions of a native library inside a library of `aot-lib`, which many threads call at a time."""
    program = write(tmp_path, INSIDE, "inside.py")
    assert main(["aot-lib", str(program), "--export", "steps,squares,alive", "--prefix", "ins", "-o", str(tmp_path / "out"), "--link-lib", *given(built)]) == 0
    made = ctypes.CDLL(capsys.readouterr().out.split("\n")[0])
    functions = {name: getattr(made, f"ins_{name}") for name in ("steps", "squares", "alive")}

    def call(name, *args):
        out = ctypes.c_int64(-1)
        status = functions[name](*map(ctypes.c_int64, args), ctypes.byref(out))
        return out.value if status == 0 else status

    def work(k):
        return [(call("steps", k, n), call("squares", n)) for n in range(50)]

    before = call("alive")
    assert call("steps", 2, 3) == 10 and call("alive") == before + 1        # the counter was given back
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        for k, got in enumerate(pool.map(work, range(8))):
            assert got == [(k * n + 4, sum(i * i for i in range(n))) for n in range(50)]
    assert call("steps", -1, 1) != 0
    which, message = ctypes.c_char_p(), ctypes.c_char_p()
    assert made.ins_last_error(ctypes.byref(which), ctypes.byref(message)) == 0
    assert (which.value, message.value) == (b"ValueError", b"a negative step")
    if sys.platform != "win32":                                 # those stay inside (this one marks them as exported for Windows)
        assert not any(hasattr(made, inner) for inner in ("add", "mathlib_free", "counter_open"))


def test_what_a_library_refuses_of_one(tmp_path, built, capsys):
    def said(text, *more):
        assert main(["aot-lib", str(write(tmp_path, text, "inside.py")), "--export", "squares", "--prefix", "ins", "-o",
                     str(tmp_path / "out"), *more]) == 1
        return capsys.readouterr().err

    err = said(INSIDE.replace(", thread_safe=True", ""), "--link-lib", *given(built))
    assert "aot/extern-library" in err and "thread_safe=True" in err
    err = said(INSIDE.replace("[0] * n", '[len(extern.beside("w.bin"))] * n'), "--link-lib", *given(built))
    assert "aot/extern-library" in err and "has none" in err
    assert "has no link input" in said(INSIDE)
    assert "`gone`, which the program calls" in said(INSIDE.replace('"total"', '"gone"'), "--link-lib", *given(built))
    (tmp_path / "w.bin").write_bytes(b"x")
    (tmp_path / "inside.link.toml").write_text('[common]\nbeside = ["w.bin"]\n')
    assert "which only a program has" in said(INSIDE, "--link-lib", *given(built))


def test_cpython_refuses_what_aot_refuses(tmp_path, built, monkeypatch):
    monkeypatch.setenv(extern.VARIABLE, str(built))
    lib = extern.library("mathlib")

    @lib.function("add")
    def add(a: int, b: list[str]) -> int: ...

    @lib.function("nothing")
    def nothing() -> int: ...

    @lib.function("add")
    def right(a: int, b: int) -> int: ...

    @lib.handle(release="counter_free")
    class Counter: ...

    @lib.function("counter_next")
    def following(c: Counter) -> int: ...

    following.__wrapped__.__annotations__["c"] = Counter            # (a local class has no name a string could find)
    with pytest.raises(TypeError, match="a `Counter` comes only from a function of its library"):
        Counter()
    with pytest.raises(TypeError, match="`following` takes a `Counter`, not int"):
        following(3)
    with pytest.raises(TypeError, match="must be a class without bases"):
        lib.handle(release="counter_free")(type("C", (), {"x": 1}))
    with pytest.raises(TypeError, match="must be a class without bases"):
        lib.handle(release="counter_free")(type("C", (), {"__slots__": ()}))

    @lib.function("counter_open", fallible=True, raises=(ValueError,))
    def opened(step: int) -> Counter: ...

    opened.__wrapped__.__annotations__["return"] = Counter
    one = opened(2)
    for copied in (copy.copy, copy.deepcopy, pickle.dumps):
        with pytest.raises(TypeError, match="a `Counter` is not copied"):
            copied(one)
    for declared in (lambda a, b=1: 0, lambda *, a: 0, lambda *a: 0, lambda **a: 0, lambda a, /: 0):
        with pytest.raises(TypeError, match="takes plain parameters without defaults"):
            lib.function("add")(declared)
    assert lib._calls is extern.library("mathlib")._calls           # two modules, one library: one lock
    with pytest.raises(TypeError, match="is not `fallible` but declares `raises`"):
        lib.function("f", raises=(ValueError,))(lambda a: 0)
    with pytest.raises(TypeError, match="cannot raise `OSError`"):
        lib.function("f", fallible=True, raises=(OSError,))(lambda a: 0)
    with pytest.raises(TypeError, match=r"of type `list\[str\]`"):
        add(1, ["2"])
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
    assert aotlink.link_inputs(["any"], [str(tmp_path / "x.o")], []) == [str((tmp_path / "x.o").resolve())]


def link_file(program, text):
    path = program.with_suffix(".link.toml")
    path.write_text(text, encoding="utf-8")
    return path


def test_the_link_file_beside_the_program(tmp_path, built, capsys, monkeypatch):
    """The library is named in a file, by a path that starts at the file; another folder to start in changes nothing."""
    (tmp_path / "project").mkdir()
    program = write(tmp_path / "project", PROGRAM)
    where = os.path.relpath(Path(given(built)[0]), program.parent).replace("\\", "/")
    link_file(program, f"[common]\nlink-lib = ['{where}']\n")
    monkeypatch.chdir(tmp_path)
    assert main(["aot-build", str(program), "-o", str(tmp_path / "prog")]) == 0
    exe = capsys.readouterr().out.strip().splitlines()[-1]
    assert subprocess.run([exe], capture_output=True).returncode == 0


def test_the_tables_of_a_link_file(tmp_path, monkeypatch):
    monkeypatch.setattr(aotlink, "target", lambda: ("linux", "linux-arm64"))
    path = link_file(tmp_path / "app.py", """
        [common]
        link-lib = ["libs/liba.a", "b"]
        link-folder = ["out"]
        [linux]
        system-lib = ["pthread"]
        [linux-arm64]
        system-lib = ["dl"]
        [linux-x86_64]
        system-lib = ["no"]
        [macos]
        framework = ["Metal"]
        """)
    assert aotlink.read(path) == aotlink.Inputs([str(tmp_path / "libs/liba.a"), "b"], [tmp_path / "out"], ["pthread", "dl"], [])


@pytest.mark.parametrize(("text", "why"), [
    ("[common\n", "aot/link-file: "),
    ("[linux-riscv]\n", "`linux-riscv` is none of the tables common, macos"),
    ("link-lib = ['a']\n", "`link-lib` is none of the tables"),
    ("[common]\nlibs = ['a']\n", "[common] has the key `libs`, which is none of link-lib, link-folder"),
    ("[common]\nlink-lib = 'a'\n", "`link-lib` of [common] must be a list of strings"),
    ("[common]\n[windows]\n[macos-x86_64]\n", "aot/link-target: "),
])
def test_a_link_file_that_does_not_fit(tmp_path, monkeypatch, capsys, text, why):
    monkeypatch.setattr(aotlink, "target", lambda: ("linux", "linux-arm64"))
    program = write(tmp_path, PROGRAM)
    link_file(program, text)
    assert main(["aot-build", str(program), "-o", str(tmp_path / "prog")]) == 1
    assert why in capsys.readouterr().err


def test_the_flags_of_the_system_libraries(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    assert aotlink.system_flags(["z", "c++", "z"], ["Metal"], False) == ["-lz", "-lc++", "-framework", "Metal"]
    assert aotlink.system_flags(["ws2_32", "ntdll.lib"], [], True) == ["ws2_32.lib", "ntdll.lib"]
    for wrong in ("-Wl,-x", "a b", "../z", ""):
        with pytest.raises(aotlink.LinkError, match="is not the name of a library"):
            aotlink.system_flags([wrong], [], False)
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(aotlink.LinkError, match="is for macOS only"):
        aotlink.system_flags([], ["Metal"], False)


@pytest.mark.skipif(sys.platform != "darwin", reason="a library and a framework that every macOS has")
def test_a_library_that_needs_the_system(tmp_path, capsys):
    c = tmp_path / "sums.c"
    c.write_text("""#include <stdint.h>
#include <zlib.h>
#include <CoreFoundation/CoreFoundation.h>
int64_t sums(int64_t n) { return (int64_t)adler32(1, (const Bytef *)&n, 1); }
int64_t after(int64_t n) { return CFAbsoluteTimeGetCurrent() > 0 ? n : 0; }
""", encoding="utf-8")
    cc = cbuild.compiler()
    subprocess.run([*cc, "-c", str(c), "-o", str(tmp_path / "sums.o")], check=True)
    program = write(tmp_path, """from typedpython import extern

lib = extern.library("sums")


@lib.function("sums")
def sums(n: int) -> int: ...


@lib.function("after")
def after(n: int) -> int: ...


if __name__ == "__main__":
    print(sums(7), after(5))
""")
    start = ["aot-build", str(program), "-o", str(tmp_path / "prog")]
    assert main([*start, "--link-lib", str(tmp_path / "sums.o")]) == 1
    said = capsys.readouterr().err
    assert "aot/link-symbol: a linked library needs " in said and "`adler32`" in said and "--framework" in said
    assert main([*start, "--link-lib", str(tmp_path / "sums.o"), "--system-lib", "z", "--framework", "CoreFoundation"]) == 0
    assert subprocess.run([str(tmp_path / "prog")], capture_output=True, text=True).stdout == "524296 5\n"
    link_file(program, "[common]\nlink-lib = ['sums.o']\n[macos]\nsystem-lib = ['z']\nframework = ['CoreFoundation']\n")
    assert main(start) == 0


BESIDE = """from typedpython import extern

lib = extern.library("mathlib")


@lib.function("length")
def length(text: str) -> int: ...


def weights() -> str:
    return extern.beside("weights é.bin")


if __name__ == "__main__":
    both = [weights(), extern.beside("b.bin")]
    print(weights())
    print(both[1], length(both[0]) == len(both[0].encode()))
"""


def test_a_file_beside_the_program(tmp_path, built):
    """In CPython the folder of the source, in AOT that of the executable, also through a link and from another folder."""
    (tmp_path / "src").mkdir()
    (tmp_path / "weights é.bin").write_bytes(b"1234")
    program = write(tmp_path / "src", BESIDE)
    exe = aot.build(program, tmp_path / "out" / "prog", link_libs=given(built), beside=[tmp_path / "weights é.bin"])
    assert (exe.parent / "weights é.bin").read_bytes() == b"1234"
    env = {**os.environ, extern.VARIABLE: str(built), "PYTHONPATH": str(MAIN_PY), "PYTHONUTF8": "1"}

    def lines(folder):
        folder = folder.resolve()
        return [str(folder / "weights é.bin"), f"{folder / 'b.bin'} True"]

    run = subprocess.run([sys.executable, str(program)], capture_output=True, encoding="utf-8", env=env, cwd=tmp_path)
    assert run.stdout.splitlines() == lines(tmp_path / "src"), run.stderr
    run = subprocess.run([str(exe)], capture_output=True, encoding="utf-8", cwd=tmp_path)
    assert (run.returncode, run.stdout.splitlines()) == (0, lines(tmp_path / "out")), run.stderr
    if sys.platform != "win32":
        (tmp_path / "elsewhere").symlink_to(exe)
        run = subprocess.run([str(tmp_path / "elsewhere")], capture_output=True, encoding="utf-8")
        assert run.stdout.splitlines() == lines(tmp_path / "out")


def test_beside_in_two_modules_and_without_a_library(tmp_path):
    write(tmp_path, "from typedpython import extern\n\n\ndef where() -> str:\n    return extern.beside('a')\n", "helper.py")
    program = write(tmp_path, "from typedpython import extern\n\nimport helper\n\n\nif __name__ == '__main__':\n"
                              "    print(helper.where(), extern.beside('a') == helper.where(), extern.beside('b'))\n")
    exe = aot.build(program, tmp_path / "prog")
    folder = tmp_path.resolve()
    assert subprocess.run([str(exe)], capture_output=True, encoding="utf-8").stdout.strip() == f"{folder / 'a'} True {folder / 'b'}"


DATA = """from typedpython import extern

lib = extern.library("mathlib")


@lib.handle(release="counter_free")
class Counter: ...


@lib.function("counter_open", fallible=True, raises=(ValueError,))
def counter(start: int) -> Counter: ...


@lib.function("keep")
def keep(d: extern.Data, by: int) -> int: ...


@lib.function("at")
def at(i: int) -> int: ...


class Model:
    weights: extern.Data

    def __init__(self, weights: extern.Data) -> None:
        self.weights = weights

    def size(self) -> int:
        return keep(self.weights, 2)


def weights() -> extern.Data:
    return extern.data("weights é.bin")


if __name__ == "__main__":
    model = Model(weights())
    print(model.size(), at(0), at(4095), at(4096), at(4999))
    print(keep(by=10, d=extern.data("empty.bin")), extern.beside("x")[-1])
    try:
        d = extern.data("none.bin")
        print(keep(d, 1))
    except ValueError as e:
        print(e)
"""


def test_the_bytes_of_a_file_of_the_program(tmp_path, built, capfd):
    """Beside the program or inside the executable: the same text and the same bytes, and the library may keep the pointer."""
    (tmp_path / "src").mkdir()
    data = bytes(range(250)) * 20
    (tmp_path / "src" / "weights é.bin").write_bytes(data)
    (tmp_path / "src" / "empty.bin").write_bytes(b"")
    program = write(tmp_path / "src", DATA)
    files = [tmp_path / "src" / "weights é.bin", tmp_path / "src" / "empty.bin"]
    lines = [f"10001 0 {data[4095]} {data[4096]} 249", "1 x", "there is no file `none.bin` beside the program"]
    env = {**os.environ, extern.VARIABLE: str(built), "PYTHONPATH": str(MAIN_PY), "PYTHONUTF8": "1"}
    run = subprocess.run([sys.executable, str(program)], capture_output=True, encoding="utf-8", env=env)
    got = run.stdout.splitlines()
    assert [got[0], got[1][1:], got[2]] == [lines[0], lines[1][1:], lines[2]], run.stderr         # (an empty file lies anywhere)
    for name, options in (("beside", {"beside": files}), ("inside", {"inside": files}), ("both", {"beside": files[:1], "inside": files[1:]})):
        exe = aot.build(program, tmp_path / name / "prog", link_libs=given(built), **options)
        assert sorted(f.name for f in exe.parent.iterdir()) == sorted([exe.name, *(f.name for f in options.get("beside", []))])
        run = subprocess.run([str(exe)], capture_output=True, encoding="utf-8")
        got = run.stdout.splitlines()
        assert run.returncode == 0 and [got[0], got[1][1:], got[2]] == [lines[0], lines[1][1:], lines[2]], (name, run.stdout, run.stderr)
    exe.parent.joinpath("weights é.bin").unlink()
    run = subprocess.run([str(exe)], capture_output=True, encoding="utf-8")
    assert run.returncode == 1 and run.stderr.splitlines()[-1] == "ValueError: there is no file `weights é.bin` beside the program"


def test_msvc_writes_no_import_library_beside_the_program(tmp_path, monkeypatch):
    """A linked object with `__declspec(dllexport)` makes the linker write prog.lib and prog.exp: into the folder of the objects."""
    monkeypatch.setattr(cbuild, "_is_msvc", lambda: True)
    monkeypatch.setattr(cbuild, "msvc_env", dict)
    monkeypatch.setattr(cbuild, "_msvc_cl", lambda env: "cl")
    cmd, _ = cc.command(tmp_path / "work" / "program.c", tmp_path / "out" / "prog.exe", tmp_path / "work", inputs=("m.lib",), system=("ws2_32.lib",))
    at = cmd.index("/link")
    assert cmd[at + 1:] == [f"/IMPLIB:{tmp_path / 'work' / 'program.lib'}"]
    assert {"m.lib", "ws2_32.lib", f"/Fe{tmp_path / 'out' / 'prog.exe'}"} <= set(cmd[:at])


def test_what_data_refuses(tmp_path, built, capsys):
    start = "from typedpython import extern\n\nlib = extern.library('mathlib')\n\n\n@lib.function('keep')\n"
    for text, rule in ((start + "def f() -> extern.Data: ...\n\n\nif __name__ == '__main__':\n    f()\n", "aot/extern-type"),
                       (start + "def f(d: extern.Data) -> int: ...\n\n\nif __name__ == '__main__':\n    f(extern.Data())\n", "aot/extern-handle"),
                       ("from typedpython import extern\n\nif __name__ == '__main__':\n    d = extern.data('a')\n", "aot/extern-dynamic"),
                       ("from typedpython import extern\n\nif __name__ == '__main__':\n    d = extern.data('a/b')\n", "aot/extern-beside"),
                       ("from typedpython import extern\n\nif __name__ == '__main__':\n    d = extern.data('a' + 'b')\n", "aot/extern-dynamic")):
        with pytest.raises(aot.AotError) as e:
            aot.build(write(tmp_path, text), tmp_path / "prog")
        assert [f.rule for f in e.value.findings][:1] == [rule], e.value.findings
    with pytest.raises(TypeError, match="comes only from `extern.data`"):
        extern.Data()
    with pytest.raises(ValueError, match="there is no file `none` beside the program"):
        extern.data("none")
    program = write(tmp_path, "if __name__ == '__main__':\n    print(1)\n")
    (tmp_path / "a.bin").write_bytes(b"1")
    assert main(["aot-build", str(program), "-o", str(tmp_path / "prog"), "--inside", str(tmp_path / "a.bin")]) == 1
    assert "which alone reads a file of `--inside`" in capsys.readouterr().err


def test_the_object_that_holds_a_file_for_msvc(tmp_path):
    (tmp_path / "a.bin").write_bytes(b"12345")
    for machine, number in (("AMD64", 0x8664), ("ARM64", 0xAA64)):
        made = Path(aotlink.inside_objects([tmp_path / "a.bin"], tmp_path, machine)[0]).read_bytes()
        kind, sections, _, symbols, count = struct.unpack_from("<HHIII", made)
        size, at = struct.unpack_from("<II", made, 20 + 16)
        assert (kind, sections, count, made[at:at + size], symbols) == (number, 1, 1, b"12345\0", at + size)
        flags = struct.unpack_from("<I", made, 20 + 36)[0]
        assert 1 << ((flags >> 20 & 15) - 1) == 4096 and flags & 0x40000040 == 0x40000040       # link.exe refuses more: LNK1164
        assert made[symbols:symbols + 8] == b"tpi_0\0\0\0" and struct.unpack_from("<I", made, symbols + 18) == (4,) and len(made) == symbols + 22


@pytest.mark.parametrize(("name", "rule"), [("'a/b'", "aot/extern-beside"), ("'..'", "aot/extern-beside"), ("''", "aot/extern-beside"),
                                            ("'c:x'", "aot/extern-beside"), ("'a' + 'b'", "aot/extern-dynamic")])
def test_what_beside_refuses(tmp_path, name, rule):
    program = write(tmp_path, f"from typedpython import extern\n\nif __name__ == '__main__':\n    print(extern.beside({name}))\n")
    with pytest.raises(aot.AotError) as e:
        aot.build(program, tmp_path / "prog")
    assert [f.rule for f in e.value.findings] == [rule]
    if rule == "aot/extern-beside":
        with pytest.raises(ValueError, match="is not the name of a file beside the program"):
            extern.beside(eval(name))


def test_the_files_that_are_put_beside(tmp_path, capsys):
    program = write(tmp_path, "if __name__ == '__main__':\n    print(1)\n")
    (tmp_path / "data").mkdir()
    a = tmp_path / "data" / "a.bin"
    a.write_bytes(b"old")
    link_file(program, "[common]\nbeside = ['data/a.bin']\n")
    start = ["aot-build", str(program), "-o", str(tmp_path / "out" / "prog")]
    assert main(start) == 0
    there = tmp_path / "out" / "a.bin"
    first = there.stat()
    assert main(start) == 0 and there.stat().st_ino == first.st_ino and there.stat().st_ctime_ns == first.st_ctime_ns   # not copied again
    a.write_bytes(b"newer")
    assert main(start) == 0 and there.read_bytes() == b"newer" and len(list(there.parent.iterdir())) == 2
    (tmp_path / "a.bin").write_bytes(b"x")
    capsys.readouterr()
    for wrong, why in ((tmp_path / "no.bin", "does not exist"), (tmp_path / "a.bin", "two files of the program")):
        assert main([*start, "--beside", str(wrong)]) == 1
        assert why in capsys.readouterr().err


def test_a_function_that_no_library_has(tmp_path):
    (tmp_path / "m.c").write_text("#include <stdint.h>\nvoid other_one(void);\nint64_t f(int64_t a) { other_one(); return a; }\n")
    if cbuild._is_msvc():
        env = cbuild.msvc_env()
        subprocess.run([cbuild._msvc_cl(env), "/nologo", "/c", "m.c", "/Fom.o"], cwd=tmp_path, check=True, env=env, capture_output=True)
    else:
        subprocess.run(["cc", "-c", "m.c", "-o", "m.o"], cwd=tmp_path, check=True, capture_output=True)
    program = write(tmp_path, """from typedpython import extern
lib = extern.library("mm")


@lib.function("f", fallible=True, raises=(ValueError,))
def f(a: int) -> int: ...


@lib.function("gone")
def g(a: int) -> int: ...


if __name__ == "__main__":
    print(f(2), g(1))
""")
    with pytest.raises(aotlink.LinkError) as e:
        aot.build(program, tmp_path / "prog", link_libs=[str(tmp_path / "m.o")])
    said = str(e.value)
    assert said.startswith("aot/link-symbol: no library that is linked has `gone`, `mm_last_error`, which the program calls")
    assert "needs `other_one`" in said


def test_what_the_linkers_say():
    for text in ('Undefined symbols for architecture arm64:\n  "_gone", referenced from:\n', "p.c:(.text+0x1): undefined reference to `gone'\n",
                 "ld.lld: error: undefined symbol: gone\n", "p.obj : error LNK2019: unresolved external symbol gone referenced in function main\n"):
        assert "has `gone`, which" in str(aotlink.missing("x = gone(1);", text)), text
    assert aotlink.missing("x", "clang: error: no input files") is None
