"""TypedPython AOT, tier O step 3d (PR-D1d, #443): `__del__` in libraries and at interpreter shutdown (docs/design/typedpython-aot.md
6.3.4; agent proposal, not owner-confirmed).

Shutdown. CPython finalises the globals that are still alive at the end in no defined order, so the verifier refuses what depends
on it: a module global (a name bound in the entry guard) that holds an instance of a class with a finalizer, or a container of
them, must be unbound by a top-level `del NAME` or `NAME = None` after the last statement that binds it (`aot/del-global`).
Measured on CPython 3.15.0rc1 free-threaded: an uncaught exception releases the frames it kept first, then the globals; `sys.exit`
the same without the traceback. Two globals alive at once across something that can fail are refused (their order at shutdown is
unspecified); a function default or a class attribute that holds an instance is refused too.

Library. No class handle crosses the C-ABI, every instance dies inside the exported call on the calling thread, an error that leaves
`__del__` goes to standard error as rule (A) says and does not set `last_error`, and a signature that mentions a class with a
finalizer is `aot/library-type`. The library tests call the library from a child process beside the same module under CPython.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from test_aot_tier_d1a import (PRE, GUARD, assert_same, balanced, detects, run_both, same, source)  # noqa: F401
from test_aot_tier_s1 import _env, _last, _need_cc, _write
from typedpython import aot, aotcheck
from typedpython.aot import emit as emit_mod
from typedpython.aot import library as library_mod
from typedpython.aot.program import MAIN

REPO = Path(__file__).resolve().parents[4]


def prog(body: str) -> str:
    """PRE (the class D, `mk`) and a program that carries its own entry guard."""
    return PRE + body


SHUTDOWN_OK = {
    "del_global": '''
def main() -> None:
    a = mk("a")
    print("main", a.tag())


if __name__ == "__main__":
    g = mk("g")
    main()
    del g
    print("end")
''',
    "none_global": '''
def main() -> None:
    print("main")


if __name__ == "__main__":
    g: "D | None" = mk("g")
    main()
    g = None
    print("end")
''',
    "two_sequential": '''
def main() -> None:
    print("main")


if __name__ == "__main__":
    a = mk("a")
    main()
    del a
    b = mk("b")
    main()
    del b
    print("end")
''',
    "rebind_then_del": '''
if __name__ == "__main__":
    g = mk("g1")
    print("one")
    g = mk("g2")
    print("two")
    del g
    print("end")
''',
    "overlap_without_calls": '''
if __name__ == "__main__":
    a = mk("a")
    b = mk("b")
    print("both")
    del b
    del a
    print("end")
''',
    "cascade_global": '''
if __name__ == "__main__":
    g = D("g", D("h", mk("i")))
    print("built")
    del g
    print("end")
''',
    "uncaught_after_global": '''
def main() -> None:
    a = mk("a")
    raise ValueError("x")


if __name__ == "__main__":
    g = mk("g")
    main()
    del g
    print("end")
''',
    "exit_after_global": '''
import sys


def main() -> None:
    a = mk("a")
    sys.exit(3)


if __name__ == "__main__":
    g = mk("g")
    main()
    del g
    print("end")
''',
    "caught_then_del": '''
def main() -> None:
    a = mk("a")
    raise ValueError("x")


if __name__ == "__main__":
    g = mk("g")
    try:
        main()
    except ValueError:
        print("caught")
    del g
    print("end")
''',
    "global_list_of_locals": '''
def work() -> int:
    l = [mk("a"), mk("b")]
    return len(l)


if __name__ == "__main__":
    g = mk("g")
    print(work())
    del g
''',
}

SHUTDOWN_REFUSE = {
    "alive_at_end": '''
def main() -> None:
    print("main")


if __name__ == "__main__":
    g = mk("g")
    main()
''',
    "del_in_branch": '''
def flag() -> int:
    return 1


if __name__ == "__main__":
    g = mk("g")
    if flag() > 0:
        del g
''',
    "rebound_after_del": '''
if __name__ == "__main__":
    g = mk("g")
    del g
    g = mk("h")
''',
    "overlap_with_call": '''
def main() -> None:
    print("main")


if __name__ == "__main__":
    a = mk("a")
    b = mk("b")
    main()
    del b
    del a
''',
    "none_for_non_optional_still_alive": '''
if __name__ == "__main__":
    a = mk("a")
    b = mk("b")
    del a
''',
    "module_level_global": '''
g = D("g", None)


def main() -> None:
    print("x")


if __name__ == "__main__":
    main()
''',
    "function_default": '''
def f(d: "D | None" = D("x", None)) -> int:
    return 1


if __name__ == "__main__":
    print(f())
''',
    "class_attribute": '''
class K:
    __slots__ = ("n",)
    n: int
    shared = D("s", None)

    def __init__(self, n: int) -> None:
        self.n = n


if __name__ == "__main__":
    print(K(1).n)
''',
}


@pytest.mark.parametrize("name", list(SHUTDOWN_OK))
def test_shutdown_corpus_matches_cpython(tmp_path: Path, name: str):
    nat, py, stats = run_both(tmp_path, prog(SHUTDOWN_OK[name]), name, defines=("TPA_DEL_STATS",))
    assert_same(nat, py, name)
    assert balanced(stats), (name, stats)


@pytest.mark.parametrize("name", list(SHUTDOWN_REFUSE))
def test_a_global_alive_at_the_end_is_refused(tmp_path: Path, name: str):
    src = _write(tmp_path, prog(SHUTDOWN_REFUSE[name]), "refused.py")
    with pytest.raises(aot.AotError) as err:
        aot.generate(src)
    rules = {f.rule for f in err.value.findings}
    assert "aot/del-global" in rules, (name, rules)
    hit = next(f for f in err.value.findings if f.rule == "aot/del-global")
    assert hit.line >= 1 and hit.path.endswith("refused.py")


def test_mutant_global_left_to_shutdown_is_noticed(tmp_path: Path, monkeypatch):
    """Without the check that refuses a global alive at the end, the binary ends without running its `__del__` (nothing finalises
    it), where CPython prints it at shutdown: the program differs from CPython."""
    monkeypatch.setattr(emit_mod._Fn, "main_globals_unbound", lambda self, names: True)
    nat, py, _ = run_both(tmp_path, prog(SHUTDOWN_REFUSE["alive_at_end"]), "alive")
    assert not same(nat, py)


def test_mutant_globals_released_before_the_kept_frames(tmp_path: Path, monkeypatch):
    """An uncaught exception releases the frames it kept before the globals; a build that released the entry's slots at the raise
    prints the global first."""
    real = emit_mod._Fn.del_releases

    def at_the_raise(self):
        lines = real(self)
        if self.f.name != MAIN:
            return lines
        return [x.replace("tpa_keep_frame(tp_fg);", "tpa_fgroup_release(tp_fg);") for x in lines]
    monkeypatch.setattr(emit_mod._Fn, "del_releases", at_the_raise)
    bad = 0
    for n in ("uncaught_after_global", "exit_after_global"):
        try:
            nat, py, _ = run_both(tmp_path, prog(SHUTDOWN_OK[n]), "m_" + n)
        except aot.AotError:
            bad += 1
            continue
        bad += not same(nat, py)
    assert bad == 2


# --- aot-check and the benchmarks ----------------------------------------------------------------------------------------

def test_aot_check_reports_a_global_holding_a_finalizable_instance(tmp_path: Path):
    p = _write(tmp_path, prog("g = D(\"g\", None)\n"), "chk.py")
    report = aotcheck.check(p, front_end=False)
    hits = [f for f in report.findings if f.rule == "aot/del-global"]
    assert hits and hits[0].kind == "error" and hits[0].name == "g", report.lines()


def test_aot_check_has_no_blocking_finding_on_the_benchmarks():
    for name in ("binary_trees", "binary_trees_region", "fannkuch", "nbody", "spectral_norm", "wordfreq"):
        report = aotcheck.check(REPO / "benchmarks" / "typedpython" / "py" / f"{name}.py")
        assert not report.blocking, (name, report.lines())


COMPILE_SET = {          # recorded from the emitter of origin/develop (the same set as before PR-D1a)
    "binary_trees.py": ["tpf_Node_x2e___init__", "tpf___tp_main", "tpf_check", "tpf_main", "tpf_make"],
    "nbody.py": ["tpf___tp_main", "tpf_advance", "tpf_energy", "tpf_main", "tpf_make_mass", "tpf_make_vx", "tpf_make_vy",
                 "tpf_make_vz", "tpf_make_x", "tpf_make_y", "tpf_make_z", "tpf_offset_momentum"],
}


def test_the_compile_set_of_the_benchmarks_is_unchanged():
    """The functions of each benchmark that the AOT emitter compiles (recorded from the emitter of origin/develop): a change here
    means a benchmark's C changed, which `test_programs_without_a_finalizer_generate_the_c_they_did_before` also pins by hash."""
    for name, want in COMPILE_SET.items():
        c = aot.generate(REPO / "benchmarks" / "typedpython" / "py" / name)
        got = sorted(set(re.findall(r"^static int (tpf_\w+)\(", c, re.M)))
        assert [w for w in want if w in got] == want, (name, got)
        assert "tpa_del" not in c and "->down" not in c, name
    c = aot.generate(REPO / "benchmarks" / "typedpython" / "py" / "binary_trees.py")
    import hashlib
    assert hashlib.sha256(c.encode()).hexdigest()[:16] == "6473eeec1b46bf3c"       # binary_trees.py, as test_aot_tier_d1a.py pins it


# --- default mode (`@compiled`) --------------------------------------------------------------------------------------------

def test_default_mode_still_keeps_a_class_with_a_finalizer_out_of_a_region(tmp_path: Path):
    from typedpython import frontend, verify
    from test_regions import SOURCE
    base = SOURCE.split("@compiled\ndef escapes")[0]
    with_del = base.replace("        self.right = right\n",
                            "        self.right = right\n\n    def __del__(self) -> None:\n        pass\n", 1)
    for name, text in (("plain", base), ("del", with_del)):
        path = tmp_path / f"{name}.py"
        path.write_text(text)
        mod, _ = verify.verify(frontend.lower(path))
        hosts = {f.name for f in mod.functions if f.regions}
        assert hosts == ({"tree_sum", "repeat"} if name == "plain" else set()), (name, hosts)


# --- library builds ---------------------------------------------------------------------------------------------------------

LIB_PRE = PRE.replace('def mk(name: str) -> D:', 'def mk(name: str) -> D:')

LIB_SOURCES = {
    "instances": '''
def run(n: int) -> int:
    a = mk(str(n))
    b = mk("b")
    print("in run", a.tag())
    return len(a.name) + len(b.name)
''',
    "list_and_cascade": '''
def run(n: int) -> int:
    l: list[D] = []
    for i in range(n):
        l.append(D("e" + str(i), mk("t" + str(i))))
    l.pop(0)
    return len(l)
''',
    "raises": '''
def inner(n: int) -> int:
    x = mk("x" + str(n))
    if n > 0:
        raise ValueError("boom")
    return n


def run(n: int) -> int:
    a = mk("a")
    return inner(n) + 1
''',
    "catches_inside": '''
def inner(n: int) -> int:
    x = mk("x")
    raise ValueError("inside")


def run(n: int) -> int:
    a = mk("a")
    try:
        inner(n)
    except ValueError:
        print("caught")
    return 7
''',
    "del_error": '''
class Z:
    __slots__ = ("z", "n")
    z: int
    n: int

    def __init__(self, z: int, n: int) -> None:
        self.z = z
        self.n = n

    def __del__(self) -> None:
        print("del z", self.n, 1 // self.z)


def run(n: int) -> int:
    z = Z(0, n)
    print("built")
    return 5
''',
    "del_error_during_unwind": '''
class Z:
    __slots__ = ("z", "n")
    z: int
    n: int

    def __init__(self, z: int, n: int) -> None:
        self.z = z
        self.n = n

    def __del__(self) -> None:
        print("del z", self.n, 1 // self.z)


def run(n: int) -> int:
    z = Z(0, n)
    raise ValueError("x")
''',
}

LIB_CALLS = {
    "instances": [1, 22], "list_and_cascade": [0, 3], "raises": [0, 1, 0], "catches_inside": [0, 0],
    "del_error": [1, 2], "del_error_during_unwind": [1],
}

CHILD_LIB = '''
import ctypes, os, sys
lib = ctypes.CDLL(sys.argv[1])
libc = ctypes.CDLL(None) if sys.platform != "win32" else None
lib.kit_init.restype = ctypes.c_int
assert lib.kit_init() == 0
last = lib.kit_last_error
last.restype = ctypes.c_int
last.argtypes = [ctypes.POINTER(ctypes.c_char_p), ctypes.POINTER(ctypes.c_char_p)]
f = lib.kit_run
f.restype = ctypes.c_int
f.argtypes = [ctypes.c_int64, ctypes.POINTER(ctypes.c_int64)]
for n in map(int, sys.argv[2:]):
    out = ctypes.c_int64()
    rc = f(n, ctypes.byref(out))
    if libc is not None:
        libc.fflush(None)   # (Windows: `cl /LD` links the C runtime statically, so the DLL's stdout is its own; see same_output)
    if rc == 0:
        msg = f"ret {out.value}"
        c, m = ctypes.c_char_p(), ctypes.c_char_p()
        assert last(ctypes.byref(c), ctypes.byref(m)) == 1, "last_error set after a success"
    else:
        c, m = ctypes.c_char_p(), ctypes.c_char_p()
        assert last(ctypes.byref(c), ctypes.byref(m)) == 0
        msg = f"err {c.value.decode()}:{m.value.decode()}"
    os.write(1, (msg + "\\n").encode())
lib.kit_shutdown()
'''

CHILD_REF = '''
import importlib.util, os, sys
spec = importlib.util.spec_from_file_location("kit_ref", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
for n in map(int, sys.argv[2:]):
    msg = None
    try:
        msg = f"ret {m.run(n)}"
    except Exception as e:
        msg = f"err {type(e).__name__}:{e}"
    sys.stdout.flush()
    os.write(1, (msg + "\\n").encode())
'''


def lib_run(tmp_path: Path, name: str, defines: tuple[str, ...] = ()):
    _need_cc()
    mod = _write(tmp_path, LIB_PRE + LIB_SOURCES[name], f"lib_{name}.py")
    files = aot.build_library(mod, tmp_path / "out", exports=["run"], prefix="kit", emit_c=tmp_path / "kit.c")
    calls = [str(n) for n in LIB_CALLS[name]]
    nat = subprocess.run([sys.executable, "-c", CHILD_LIB, str(files.library), *calls], capture_output=True, env=_env(),
                         timeout=120)
    py = subprocess.run([sys.executable, "-c", CHILD_REF, str(mod), *calls], capture_output=True, timeout=120)
    return nat, py, tmp_path / "kit.c"


def same_output(nat: bytes, py: bytes) -> bool:
    """The library child's standard output against CPython's. On Windows the DLL (`cl /LD`) carries its own static C
    runtime, whose stdout buffer the host cannot flush, so its lines reach the pipe when it unloads: there the library's
    lines and the host's `ret` / `err` lines are each compared in order, not their interleaving (Linux and macOS compare
    the whole stream, where the host flushes the shared libc after every call)."""
    if sys.platform != "win32":
        return nat == py

    def split(raw: bytes) -> tuple[list[bytes], list[bytes]]:
        lines = raw.replace(b"\r\n", b"\n").split(b"\n")
        host = [x for x in lines if x.startswith((b"ret ", b"err "))]
        return host, [x for x in lines if x and not x.startswith((b"ret ", b"err "))]

    return split(nat) == split(py)


@pytest.mark.parametrize("name", list(LIB_SOURCES))
def test_library_instances_die_inside_the_exported_call(tmp_path: Path, name: str):
    nat, py, _ = lib_run(tmp_path, name)
    assert nat.returncode == 0, nat.stderr[-800:]
    assert same_output(nat.stdout, py.stdout), (name, nat.stdout, py.stdout)
    assert _last(nat.stderr) == _last(py.stderr), (name, nat.stderr[-400:], py.stderr[-400:])


def test_a_del_error_goes_to_stderr_and_not_to_last_error(tmp_path: Path):
    nat, py, _ = lib_run(tmp_path, "del_error")
    assert _last(nat.stderr) == b"ZeroDivisionError: division by zero"
    assert nat.stdout.count(b"ret 5") == 2 and b"err" not in nat.stdout


def test_a_del_error_during_an_unwind_keeps_the_pending_error(tmp_path: Path):
    nat, py, _ = lib_run(tmp_path, "del_error_during_unwind")
    assert b"err ValueError:x" in nat.stdout
    assert _last(nat.stderr) == b"ZeroDivisionError: division by zero"


LIB_REFUSE = {
    "param": ("def run(d: D) -> int:\n    return len(d.name)\n", "aot/library-type"),
    "return": ("def run(n: int) -> D:\n    return mk(str(n))\n", "aot/library-type"),
    "list_param": ("def run(l: list[D]) -> int:\n    return len(l)\n", "aot/library-type"),
    "list_return": ("def run(n: int) -> list[D]:\n    return [mk(str(n))]\n", "aot/library-type"),
    "global": ("g = D(\"g\", None)\n\n\ndef run(n: int) -> int:\n    return n\n", "aot/del-global"),
}


@pytest.mark.parametrize("name", list(LIB_REFUSE))
def test_a_library_refuses_what_has_no_defined_moment(tmp_path: Path, name: str):
    body, rule = LIB_REFUSE[name]
    mod = _write(tmp_path, LIB_PRE + body, "lib_refused.py")
    with pytest.raises(aot.AotError) as err:
        aot.build_library(mod, tmp_path / "out", exports=["run"], prefix="kit")
    assert rule in {f.rule for f in err.value.findings}, {f.rule for f in err.value.findings}
    assert "aot/del-library" not in {f.rule for f in err.value.findings}


def test_a_library_without_a_finalizer_generates_the_c_it_did_before(tmp_path: Path):
    mod = _write(tmp_path, "def run(n: int) -> int:\n    return n + 1\n", "plain_lib.py")
    c = aot.generate_library(mod, exports=["run"], prefix="kit")
    text = c if isinstance(c, str) else getattr(c, "c", str(c))
    assert "tpa_lib_drop_keep" not in text and "tpa_del" not in text


def test_mutant_library_keeps_the_frames_of_a_failed_call(tmp_path: Path, monkeypatch):
    """A library that did not drop the frames a failed call kept would run their `__del__` at the next call (or never)."""
    monkeypatch.setattr(library_mod._Export, "drop_keep", False)
    _need_cc()
    nat, py, _ = lib_run(tmp_path, "raises")
    assert nat.stdout != py.stdout or nat.returncode != 0
