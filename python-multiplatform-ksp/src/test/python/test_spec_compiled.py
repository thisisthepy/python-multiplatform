"""`typedpython/spec_compiled.py` (#736): the same spec on the same values in CPython and in compiled code.

Each test builds one small program (the C compiler is the only cost), so the values are few.
"""
from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from typedpython import aot, spec_compiled
from typedpython.spec import collect

ROOT = Path(__file__).resolve().parents[4]
MAIN = "python-multiplatform-ksp/src/main/python"


def specs(tmp_path: Path, text: str, name: str = "spec_case.py") -> dict:
    p = tmp_path / name
    p.write_text(textwrap.dedent(text).lstrip(), encoding="utf-8")
    return {s.function.__name__: s for s in collect([p])}


SCALARS = """
    from dataclasses import dataclass
    from typedpython.spec import spec, assume

    @dataclass
    class Point:
        x: int
        y: int

    def shifted(p: Point, d: int) -> Point:
        return Point(p.x + d, p.y - d)

    def total(xs: list[int]) -> int:
        t = 0
        for x in xs:
            t += x
        return t

    @spec("scalars behave", id="S-1")
    def scalars(a: int, b: int, x: float, flag: bool, s: str, t: str) -> None:
        assume(b != 0)
        assert a * b == b * a
        assert (a // b) * b + a % b == a
        assert x == x or x != x
        assert (not flag) or (a == a)
        assert len(s + t) == len(s) + len(t)
        assert (s + t).startswith(s) if s == "" else True

    @spec("lists and classes behave", id="S-2")
    def structures(xs: list[int], p: Point, d: int) -> None:
        q = shifted(p, d)
        assert q.x + q.y == p.x + p.y
        ys = xs + xs
        whole = total(ys)
        assert whole == 2 * total(xs)
"""


def test_present_compiler_agrees_on_every_value(tmp_path):
    found = specs(tmp_path, SCALARS)
    for s in found.values():
        r = spec_compiled.run_compiled(s, "aot", seed=3, count=40)
        assert (r.status, r.detail) == ("tested", r.detail), r
        assert "the same outcome" in r.detail


def test_a_wrong_operator_is_a_compiler_defect(tmp_path, monkeypatch):
    found = specs(tmp_path, """
        from typedpython.spec import spec

        @spec("minus is plus of the negative", id="W-1")
        def minus(a: int, b: int) -> None:
            assert a - b == a + (-b)
    """)
    real = aot.generate
    monkeypatch.setattr(aot, "generate", lambda *a, **k: real(*a, **k).replace("tpa_int_sub(", "tpa_int_add("))
    r = spec_compiled.run_compiled(found["minus"], "aot", seed=1, count=50)
    assert r.status == spec_compiled.STATUS_DIFFERS, r
    assert "assertion failed" in r.error and r.choices
    again = spec_compiled.run_compiled(found["minus"], "aot", seed=1, replay=r.choices)
    assert again.status == spec_compiled.STATUS_DIFFERS       # the printed replay reproduces it


def test_what_cannot_be_compiled_is_not_compiled_and_never_a_pass(tmp_path):
    found = specs(tmp_path, """
        import json
        from typedpython.spec import spec

        @spec("a dict argument has no compiled form", id="N-1")
        def takes_dict(d: dict[int, int]) -> None:
            assert len(d) >= 0

        @spec("an import the mode does not have is refused", id="N-2")
        def uses_json(n: int) -> None:
            assert json.loads(json.dumps(n)) == n

        @spec("a message the mode cannot make is refused, not left out", id="N-3")
        def message(n: int) -> None:
            assert n != n, f"{n:,}"
    """)
    for s in found.values():
        r = spec_compiled.run_compiled(s, "aot", seed=1, count=5)
        assert r.status == spec_compiled.STATUS_NOT_COMPILED and r.detail.startswith("not compiled: "), r


def test_default_mode_runs_the_spec_on_compiled_helpers(tmp_path, monkeypatch):
    monkeypatch.delenv("PYTHONPATH", raising=False)            # as on CI, and for who runs the command
    found = specs(tmp_path, """
        from typedpython.spec import spec

        def total(xs: list[int]) -> int:
            t = 0
            for x in xs:
                t += x
            return t

        @spec("the total of a doubled list is twice the total", id="M-1")
        def doubles(xs: list[int]) -> None:
            ys = xs + xs
            assert total(ys) == 2 * total(xs)

        @spec("calls nothing to compile", id="M-2")
        def bare(n: int) -> None:
            assert n == n
    """)
    r = spec_compiled.run_compiled(found["doubles"], "module", seed=2, count=30)
    if sys.version_info < (3, 14):                              # (the package asks for 3.14; the rest of @spec runs on 3.13)
        assert r.status == spec_compiled.STATUS_NOT_COMPILED and "needs CPython 3.14 or newer" in r.detail, r.detail
        return
    assert r.status == "tested", r.detail
    r = spec_compiled.run_compiled(found["bare"], "module", seed=2, count=3)
    assert r.status == spec_compiled.STATUS_NOT_COMPILED


def test_line_ends_of_windows_are_taken_off_and_a_return_of_the_program_stays():
    def read(out: bytes, text_mode: bool) -> tuple:
        return spec_compiled._parse_aot(subprocess.CompletedProcess([], 0, out, b""), text_mode=text_mode)

    printed = [(b"ok\n", ("ok",)), (b"skip\n", ("skip",)), (b"assert\na\r\nb\r\n", ("assert", "a\r\nb\r")),
               (b"exc ValueError\none\ntwo\n", ("exc", "ValueError", "one\ntwo"))]
    for out, want in printed:
        assert read(out, False) == want
        assert read(out.replace(b"\n", b"\r\n"), True) == want      # as Windows writes it
    assert read(b"ok\r\r\n", True)[:2] == ("exc", "crash")          # the program itself printed "ok\r"


def test_a_folder_with_a_loaded_module_is_deleted_by_the_next_run(tmp_path, monkeypatch):
    monkeypatch.setattr(spec_compiled.tempfile, "gettempdir", lambda: str(tmp_path))
    folder = tmp_path / "spec-compiled-x"
    (folder / "out").mkdir(parents=True)
    loaded = folder / "out" / "specmod_f.pyd"
    loaded.touch()
    unlink = Path.unlink

    def refuse(path, *args, **kwargs):      # what Windows says of a loaded module
        if path == loaded:
            raise PermissionError(13, "Access is denied", str(path))
        unlink(path, *args, **kwargs)

    with monkeypatch.context() as windows:
        windows.setattr(Path, "unlink", refuse)
        spec_compiled._remove(folder)
        spec_compiled._remove_left_behind()         # still in use: nothing is lost, nothing is raised
        assert loaded.exists() and (folder / "left-behind").exists()
    other = tmp_path / "spec-compiled-running"      # of a run that goes on: it has no mark
    other.mkdir()
    spec_compiled._remove_left_behind()
    assert not folder.exists() and other.exists()


@pytest.mark.skipif(sys.version_info < (3, 14), reason="extension modules need CPython 3.14")
def test_the_report_says_why_the_default_mode_did_not_compile(tmp_path):
    found = specs(tmp_path, """
        from typedpython.spec import spec

        def wrong(n: int) -> int:
            return "no number"

        @spec("calls a helper the type check refuses", id="M-3")
        def refused(n: int) -> None:
            assert wrong(n) == n
    """)
    r = spec_compiled.run_compiled(found["refused"], "module", seed=2, count=3)
    assert r.status == spec_compiled.STATUS_NOT_COMPILED and "specmod_refused.py:" in r.detail, r.detail


def test_a_dataclass_keeps_its_own_methods_or_is_not_compiled(tmp_path):
    found = specs(tmp_path, """
        from dataclasses import dataclass
        from typedpython.spec import spec

        @dataclass
        class Span:
            start: int
            size: int

            def end(self) -> int:
                return self.start + self.size

        @dataclass
        class Checked:
            n: int

            def __post_init__(self) -> None:
                self.n = 0

        @spec("a span ends behind its start", id="D-1")
        def ends(s: Span) -> None:
            assert s.end() - s.size == s.start

        @dataclass
        class Weight:
            kg: float

        @spec("a weight equals itself, also a NaN", id="D-3")
        def itself(w: Weight) -> None:
            other = w
            assert w == other

        @spec("the value is reset", id="D-2")
        def reset(c: Checked) -> None:
            assert c.n == 0
    """)
    assert spec_compiled.run_compiled(found["ends"], "aot", seed=1, count=20).status == "tested"
    assert spec_compiled.run_compiled(found["itself"], "aot", seed=1, count=20).status == "tested"
    r = spec_compiled.run_compiled(found["reset"], "aot", seed=1, count=5)
    assert r.status == spec_compiled.STATUS_NOT_COMPILED and "__post_init__" in r.detail, r


def old_compiler(tmp_path: Path, commit: str) -> Path:
    """The compiler as it was just before `commit`, unpacked under tmp_path (skips when the history is not here)."""
    if subprocess.run(["git", "-C", str(ROOT), "cat-file", "-e", commit], capture_output=True).returncode != 0:
        pytest.skip("the history is not here")
    out = tmp_path / ("old-" + commit)
    out.mkdir()
    git = subprocess.Popen(["git", "-C", str(ROOT), "archive", commit + "^", MAIN], stdout=subprocess.PIPE)
    subprocess.run(["tar", "-x", "-C", str(out)], stdin=git.stdout, check=True)
    assert git.wait() == 0
    return out / MAIN


def test_bug_9_is_found_with_the_compiler_before_its_fix_and_not_with_this_one(tmp_path):
    found = specs(tmp_path, """
        from typedpython.spec import spec

        class C:
            n: int
            def __init__(self, n: int) -> None:
                self.n = n
            def __eq__(self, other: 'C') -> bool:
                return self.n < other.n

        @spec("a tuple holding the same instance twice equals itself", id="ALIAS-1")
        def alias(n: int) -> None:
            a = C(n)
            b = a
            assert (a, 1) == (b, 1)
    """)
    before = spec_compiled.run_compiled(found["alias"], "aot", seed=1, count=20, compiler=old_compiler(tmp_path, "ba0e20d0"))
    assert before.status == spec_compiled.STATUS_DIFFERS and before.tries <= 20, before
    assert "CPython ends normally" in before.error and "assertion failed" in before.error
    now = spec_compiled.run_compiled(found["alias"], "aot", seed=1, count=20)
    assert now.status == spec_compiled.STATUS_NOT_COMPILED and "aot/eq" in now.detail, now


@pytest.mark.parametrize("commit", ["7bf92afe", "e4720bca"])      # bug 2 (low 32 bits), bug 1 (past 64 bits)
def test_bugs_1_and_2_are_seen_in_the_argument_of_exit(tmp_path, commit):
    found = specs(tmp_path, """
        import sys
        from typedpython.spec import spec

        @spec("sys.exit hands the low 32 bits to exit", id="EXIT-1")
        def exits(code: int) -> None:
            sys.exit(code)
    """)
    r = spec_compiled.run_compiled(found["exits"], "aot", seed=1, count=60, compiler=old_compiler(tmp_path, commit))
    assert r.status == spec_compiled.STATUS_DIFFERS, r
    assert "calls exit(" in r.error
    assert spec_compiled.run_compiled(found["exits"], "aot", seed=1, count=60).status == "tested"


def test_bug_3_is_found_against_the_behaviour_of_cpython_3_15_2(tmp_path, monkeypatch):
    import threading
    found = specs(tmp_path, """
        import threading
        from typedpython.spec import spec, assume

        @spec("a NaN timeout of Event.wait is an error", id="WAIT-1")
        def waits(t: float) -> None:
            assume(t != t)
            e = threading.Event()
            e.wait(t)
    """)
    # the interpreter of the test run may be older than 3.15.2, which raises ValueError here; model it
    real = threading.Event.wait

    def wait(self, timeout=None):
        if timeout is not None and timeout != timeout:
            raise ValueError("Invalid value NaN (not a number)")
        return real(self, timeout)

    monkeypatch.setattr(threading.Event, "wait", wait)
    r = spec_compiled.run_compiled(found["waits"], "aot", seed=1, count=30, compiler=old_compiler(tmp_path, "a85ca941"))
    assert r.status == spec_compiled.STATUS_DIFFERS and "compiled code ends normally" in r.error, r
    assert spec_compiled.run_compiled(found["waits"], "aot", seed=1, count=30).status == "tested"
