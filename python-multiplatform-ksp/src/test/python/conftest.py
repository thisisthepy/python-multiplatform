import ast
import builtins
import sys
from pathlib import Path
import textwrap

import pytest

# The `typedpython_builtins.pth` of an installed wheel; the test interpreter has no such install.
builtins.compiled = getattr(builtins, "compiled", lambda f=None, /, **_k: (lambda g: g) if f is None else f)

# Prepended to every child-process script that loads a module whose source uses `@compiled`: a plain
# CPython has the builtin only when `typedpython_builtins.pth` is installed, so the child installs it.
COMPILED_SHIM = "import builtins\nif not hasattr(builtins, 'compiled'):\n    builtins.compiled = lambda f=None, /, **_k: (lambda g: g) if f is None else f\n"

FIXTURES = Path(__file__).parent / "fixtures"


def decorate_compiled(source: str) -> str:
    """`source` with `@compiled` put above every module-level def / class (above its other decorators),
    the set a whole-module mark used to cover. A source that does not parse is returned unchanged."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source
    lines = source.split("\n")
    firsts = [min([n.lineno] + [d.lineno for d in n.decorator_list]) for n in tree.body
              if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    for first in reversed(firsts):
        lines.insert(first - 1, "@compiled")
    return "\n".join(lines)


@pytest.fixture
def write(tmp_path):
    """Write a dedented source file under tmp_path and return its path."""

    def _write(name: str, source: str) -> Path:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source))
        return path

    return _write


@pytest.fixture(autouse=True)
def _collector_allowed(request, monkeypatch):
    """`@pytest.mark.collector`: a test of the cycle collector itself, whose program makes cycles in its own module (#735: by default
    that is an error, and only modules named for it may)."""
    if request.node.get_closest_marker("collector") is not None:
        from typedpython import aot

        monkeypatch.setattr(aot, "_allowed", lambda allow, modules: set(modules))


def pytest_configure(config):
    config.addinivalue_line("markers", "collector: the program of this test may have the cycle collector")


def rules(diagnostics):
    return sorted({d.rule for d in diagnostics})


def errors(diagnostics):
    return [d for d in diagnostics if d.severity == "error"]


# TP_SANITIZE=1 (tools/sanitizers.py): every extension TypedPython builds gets ASan + UBSan, and a
# sanitizer report fails the run (-fno-sanitize-recover=undefined; ASan halts). It also defines
# TP_CHECK_PROVEN: an op the verifier proved runs the checked helper and raises SystemError if the
# proof was wrong (#148), so this run catches a wrong proof that the default build would let wrap.
import os  # noqa: E402

if os.environ.get("TP_SANITIZE") == "1":
    import sys as _sys
    from typedpython import cbuild as _cbuild

    _SAN = ["-fsanitize=address,undefined", "-fno-sanitize-recover=undefined", "-g",
            "-fno-omit-frame-pointer", "-DTP_CHECK_PROVEN"]
    _orig_compiler = _cbuild.compiler

    def _sanitized_compiler():
        cmd = _orig_compiler() + _SAN
        if _sys.platform.startswith("linux"):       # keep the ASan preload out of the compiler
            cmd = ["env", "-u", "LD_PRELOAD"] + cmd
        return cmd

    _cbuild.compiler = _sanitized_compiler

    # The job turns the leak checker off, because CPython leaks at exit. An AOT program has no CPython: every one
    # built in this process runs with the checker on, whichever test starts it (#443).
    if _sys.platform.startswith("linux"):
        import subprocess as _subprocess
        from typedpython.aot import cc as _aot_cc

        _programs: set[str] = set()
        _orig_compile = _aot_cc.compile_executable
        _orig_popen = _subprocess.Popen.__init__

        def _recorded_compile(*args, **kwargs):
            out = _orig_compile(*args, **kwargs)
            _programs.add(os.path.realpath(out))
            return out

        def _popen(self, args, *rest, **kwargs):
            first = args if isinstance(args, (str, os.PathLike)) else args[0]
            if os.path.realpath(first) in _programs:
                env = dict(os.environ if kwargs.get("env") is None else kwargs["env"])
                env["ASAN_OPTIONS"] = env.get("ASAN_OPTIONS", "") + ":detect_leaks=1"
                kwargs["env"] = env
            _orig_popen(self, args, *rest, **kwargs)

        _aot_cc.compile_executable = _recorded_compile
        _subprocess.Popen.__init__ = _popen


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """Windows only: Pyrefly's pysa type report panics at `pyrefly\\lib\\report\\pysa.rs:300:22`
    ("Failed to create definitions file ... The system cannot find the path specified", seen on
    windows-latest with Pyrefly's `--report-pysa`). That is Pyrefly crashing, not TypedPython
    misbehaving, so a test that reaches it is skipped with that reason instead of failed. No other
    platform and no other PyreflyError is touched."""
    outcome = yield
    report = outcome.get_result()
    if sys.platform == "win32" and call.when == "call" and call.excinfo is not None:
        text = str(call.excinfo.value)
        if "pysa.rs:300" in text and "Failed to create definitions file" in text:
            report.outcome = "skipped"
            report.longrepr = (str(item.path), item.location[1] or 0,
                               "Skipped: Pyrefly panics in pysa.rs:300:22 on Windows (Failed to create definitions file)")


def pytest_terminal_summary(terminalreporter):
    """#716: how many files the type reports wrote. Runs in a child process (the CLI tests) are not counted."""
    from typedpython import pyrefly
    n = pyrefly.stats
    if n["calls"]:
        terminalreporter.write_line(
            f"pyrefly: {n['calls']} calls, {n['processes']} processes, {n['report_files']} report files")
