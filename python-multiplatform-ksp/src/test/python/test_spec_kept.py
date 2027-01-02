"""@spec kept results (SPEC N-18 stage 2, #736): a pass is not run again while its fingerprint is the same.

Most tests drive `cli.run` in this process with `run_spec` replaced by a counter, so that "not run" is a count and
not a guess; the tests of what only a real child can see (audit hook, files of `sys.modules`) use the real one.
"""
import argparse
import itertools
import json
import os
import py_compile
import shutil
import subprocess
import sys
import textwrap

import pytest

from typedpython.spec import Result, cli, kept

SRC = os.path.join(os.path.dirname(__file__), "..", "..", "main", "python")
HEAD = "from typedpython.spec import spec, assume\n"
BODY = '@spec("a holds", id="A-1")\ndef a(n: int):\n    assert n == n or n != n\n'
_names = itertools.count()


@pytest.fixture(autouse=True)
def root_here(tmp_path):
    (tmp_path / ".git").mkdir()     # the root of the run; else the search goes up into the repository of the test


def unique(stem):
    return f"{stem}_{next(_names)}"     # a module name no other test has imported into this process


def spec_file(tmp_path, body=BODY, name="spec_a.py", head=HEAD):
    path = tmp_path / name
    path.write_text(head + textwrap.dedent(body), encoding="utf-8", newline="\n")
    return path


def ns(*targets, **kw):
    values = dict(targets=[str(t) for t in targets], seed=None, count=200, timeout=10.0, value=None, rerun=False,
                  update=False, against=None, compiled=None, compiler=None)
    return argparse.Namespace(**{**values, **kw})


class Counter:
    """Stands for `run_spec`; the status it answers with can be changed."""

    def __init__(self, status="tested"):
        self.calls, self.status = [], status

    def __call__(self, spec, *, seed=None, count=200, timeout=10.0, replay=None):
        if spec.unwritten:
            return Result(spec.id, "unwritten", 0, seed or 0, {}, None, [], "")
        self.calls.append((spec.id, seed, count, replay))
        return Result(spec.id, self.status, count, seed if seed is not None else 7, {}, "boom" if self.status == "violated"
                      else None, [], f"{count} values tried")


@pytest.fixture
def fake(monkeypatch):
    counter = Counter()
    monkeypatch.setattr(cli, "run_spec", counter)
    return counter


def go(capsys, *targets, **kw):
    code = cli.run(ns(*targets, **kw))
    return code, capsys.readouterr().out


def results(tmp_path):
    return json.loads((tmp_path / ".typedpython-spec" / "results.json").read_text(encoding="utf-8"))


# ---------- a pass is kept, nothing else is ----------

def test_a_pass_is_kept_and_the_spec_is_not_run_again(tmp_path, capsys, fake):
    path = spec_file(tmp_path)
    code, out = go(capsys, path, seed=None, count=50)
    assert code == 0 and len(fake.calls) == 1 and "kept" not in out
    code, out = go(capsys, path, count=50)
    assert code == 0 and len(fake.calls) == 1, "the second run started the spec again"
    line = next(l for l in out.splitlines() if "A-1" in l)
    assert "kept" in line and "a holds" in line
    assert f"seed {fake.calls[0][1]}" in out and "count 50" in out and "1 kept" in out.splitlines()[-1]


@pytest.mark.parametrize("status", ["violated", "timeout", "error", "no-value"])
def test_another_result_of_the_same_fingerprint_takes_an_earlier_pass_back(tmp_path, capsys, fake, status):
    path = spec_file(tmp_path)
    go(capsys, path)
    fake.status = status
    go(capsys, path, rerun=True)
    fake.status = "tested"
    _, out = go(capsys, path)
    assert len(fake.calls) == 3 and "1 kept" not in out, "the pass answered although other values had failed"
    _, out = go(capsys, path)
    assert len(fake.calls) == 3 and "1 kept" in out


@pytest.mark.parametrize("status", ["violated", "timeout", "error", "no-value"])
def test_only_a_pass_is_kept(tmp_path, capsys, fake, status):
    path = spec_file(tmp_path)
    fake.status = status
    go(capsys, path)
    go(capsys, path)
    assert len(fake.calls) == 2
    folder = tmp_path / ".typedpython-spec" / "results.json"
    assert not folder.exists() or "A-1" not in folder.read_text(encoding="utf-8")


def test_an_unwritten_spec_is_never_kept(tmp_path, capsys, fake):
    path = spec_file(tmp_path, '@spec("later", id="U-1")\ndef u(n: int): ...\n')
    code, out = go(capsys, path)
    assert code == 0 and "not written" in out and not fake.calls
    assert "kept" not in go(capsys, path)[1]


def test_a_kept_pass_answers_only_when_its_count_is_enough(tmp_path, capsys, fake):
    path = spec_file(tmp_path)
    go(capsys, path, count=100)
    go(capsys, path, count=100)
    go(capsys, path, count=40)
    assert len(fake.calls) == 1                   # the same and a smaller count are answered
    go(capsys, path, count=101)
    assert len(fake.calls) == 2                   # more values than were tried: run
    go(capsys, path, count=101)
    assert len(fake.calls) == 2                   # and now 101 is kept


def test_a_given_seed_a_value_and_rerun_run_the_spec_again(tmp_path, capsys, fake):
    path = spec_file(tmp_path)
    go(capsys, path)
    go(capsys, path, seed=5)
    assert fake.calls[-1][1] == 5 and len(fake.calls) == 2
    go(capsys, path, "A-1", value="0")
    assert len(fake.calls) == 3 and fake.calls[-1][3] == [0]
    code, out = go(capsys, path, rerun=True)
    assert len(fake.calls) == 4 and "kept" not in out
    go(capsys, path)
    assert len(fake.calls) == 4                   # --rerun wrote a new entry, and the run after it is kept


def test_a_value_replay_does_not_write_a_result(tmp_path, capsys, fake):
    path = spec_file(tmp_path)
    go(capsys, path, "A-1", value="0")
    go(capsys, path)
    assert len(fake.calls) == 2                   # the replay of one example was no pass of the spec


def test_the_result_file_the_folder_and_its_gitignore(tmp_path, capsys, fake, monkeypatch):
    from typedpython.spec import kept
    path = spec_file(tmp_path)
    replaced = []
    real = os.replace
    monkeypatch.setattr(kept.os, "replace", lambda a, b: (replaced.append((os.path.dirname(a), os.path.dirname(b))),
                                                          real(a, b))[1])
    go(capsys, path)
    folder = tmp_path / ".typedpython-spec"
    assert sorted(p.name for p in folder.iterdir()) == [".gitignore", "results.json"]
    assert (folder / ".gitignore").read_text(encoding="utf-8").strip() == "*"
    assert replaced and all(a == b for a, b in replaced), "the file is written beside its place and replaced atomically"
    data = results(tmp_path)
    assert data["format"] == kept.FORMAT
    entry = data["specs"]["A-1"]["tested"]
    assert entry["count"] == 200 and entry["seed"] == fake.calls[0][1]
    assert entry["items"]["qualname"] == "a" and "file spec_a.py" in entry["items"]
    assert sorted(p.name for p in tmp_path.iterdir()) == [".git", ".typedpython-spec", "spec_a.py"]


@pytest.mark.parametrize("content", [b"\xff\xfe not json", b"[1, 2]", b'{"format": 99, "specs": {"A-1": {}}}',
                                     b'{"format": 1, "specs": [1]}', b'{"format": 1, "specs": {"A-1": 5}}', b""])
def test_a_results_file_that_cannot_be_used_counts_as_empty_without_an_error(tmp_path, capsys, fake, content):
    path = spec_file(tmp_path)
    folder = tmp_path / ".typedpython-spec"
    folder.mkdir()
    (folder / "results.json").write_bytes(content)
    code, out = go(capsys, path)
    assert code == 0 and len(fake.calls) == 1 and "kept" not in out
    go(capsys, path)
    assert len(fake.calls) == 1                   # and it was replaced by a usable one


def test_the_commit_of_a_pass_is_recorded_and_a_violation_shows_what_changed_since(tmp_path, capsys, fake):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    shutil.rmtree(tmp_path / ".git")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    git = lambda *a: subprocess.run(["git", *a], cwd=tmp_path, env=env, check=True, capture_output=True, text=True)  # noqa: E731
    git("init", "-q")
    helper = unique("helper")
    (tmp_path / f"{helper}.py").write_text("def twice(n):\n    return 2 * n\n", encoding="utf-8")
    path = spec_file(tmp_path, f"import {helper}\n\n@spec(\"twice\", id=\"A-1\")\ndef a(n: int):\n    assert {helper}.twice(n)\n")
    go(capsys, path)
    git("add", ".")
    git("-c", "commit.gpgsign=false", "commit", "-q", "-m", "one")
    head = git("rev-parse", "--short", "HEAD").stdout.strip()
    go(capsys, path, rerun=True)
    assert results(tmp_path)["specs"]["A-1"]["tested"]["commit"] == head
    (tmp_path / f"{helper}.py").write_text("def twice(n):\n    return n + n\n", encoding="utf-8")
    go(capsys, path)
    assert results(tmp_path)["specs"]["A-1"]["tested"]["commit"] == f"{head} with local changes"
    (tmp_path / f"{helper}.py").write_text("def twice(n):\n    return 3 * n\n", encoding="utf-8")
    fake.status = "violated"
    code, out = go(capsys, path)
    assert code == 1
    line = next(l for l in out.splitlines() if "last held" in l)
    assert f"last held: {head}" in line and f"changed since: file {helper}.py" in line


def test_a_violation_without_a_commit_still_names_what_changed(tmp_path, capsys, fake):
    path = spec_file(tmp_path)
    go(capsys, path)
    spec_file(tmp_path, BODY + "\n# changed\n")
    fake.status = "violated"
    code, out = go(capsys, path)
    assert "changed since: file spec_a.py" in out and "last held:" in out


def test_without_a_passed_entry_a_violation_says_nothing_about_last_held(tmp_path, capsys, fake):
    fake.status = "violated"
    assert "last held" not in go(capsys, spec_file(tmp_path))[1]


# ---------- the fingerprint: every item, changed, runs the spec again ----------

def reached_chain(tmp_path):
    helper, deep = unique("helper"), unique("deep")
    (tmp_path / f"{deep}.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / f"{helper}.py").write_text(f"import {deep}\n\ndef twice(n):\n    return 2 * n\n", encoding="utf-8")
    return helper, deep, spec_file(tmp_path, f"import {helper}\n\n@spec(\"a\", id=\"A-1\")\ndef a(n: int):\n"
                                             f"    assert {helper}.twice(n) == n * 2\n")


def _edit(path, extra="# changed\n"):
    path.write_text(path.read_text(encoding="utf-8") + extra, encoding="utf-8")


def _env(name, value):
    return lambda c: c.mp.setenv(name, value)


def _gil(c):
    import sysconfig
    real = sysconfig.get_config_var
    now = bool(real("Py_GIL_DISABLED"))
    c.mp.setattr(sysconfig, "get_config_var", lambda n, *a: (0 if now else 1) if n == "Py_GIL_DISABLED" else real(n, *a))


def _copy_spec_dir(c):
    from typedpython.spec import kept
    copy = c.tmp / "spec-sources"
    shutil.copytree(kept.SPEC_DIR, copy, ignore=shutil.ignore_patterns("__pycache__"))
    c.mp.setattr(kept, "SPEC_DIR", copy)
    return lambda: _edit(copy / "run.py")


class Ctx:
    def __init__(self, tmp, mp, helper, deep, path):
        self.tmp, self.mp, self.helper, self.deep, self.path = tmp, mp, helper, deep, path


FINGERPRINT = {
    "qualname": lambda c: c.path.write_text(c.path.read_text(encoding="utf-8").replace("def a(", "def b("), encoding="utf-8"),
    "file spec_a.py": lambda c: _edit(c.path),
    "file helper": lambda c: _edit(c.tmp / f"{c.helper}.py"),
    "file deep": lambda c: _edit(c.tmp / f"{c.deep}.py"),                       # a file the helper reaches
    "python version": lambda c: c.mp.setattr("sys.version", sys.version + " (another build)"),
    "python implementation": lambda c: c.mp.setattr("platform.python_implementation", lambda: "Other"),
    "python build": _gil,
    "platform": lambda c: c.mp.setattr(sys, "platform", "freebsd99"),
    "machine": lambda c: c.mp.setattr("platform.machine", lambda: "riscv-test"),
    "PYTHONOPTIMIZE": _env("PYTHONOPTIMIZE", "2"),
    "PYTHONHASHSEED": _env("PYTHONHASHSEED", "12345"),
    "typedpython/spec/run.py": None,                                            # needs a copy made before the first run
}


@pytest.mark.parametrize("item", list(FINGERPRINT))
def test_an_item_of_the_fingerprint_that_changes_runs_the_spec_again(tmp_path, capsys, fake, monkeypatch, item):
    helper, deep, path = reached_chain(tmp_path)
    ctx = Ctx(tmp_path, monkeypatch, helper, deep, path)
    change = FINGERPRINT[item]
    if change is None:
        change = _copy_spec_dir(ctx)
    monkeypatch.delenv("PYTHONOPTIMIZE", raising=False)
    monkeypatch.delenv("PYTHONHASHSEED", raising=False)
    go(capsys, path)
    go(capsys, path)
    assert len(fake.calls) == 1, "nothing changed and the spec ran again"
    change(ctx) if item != "typedpython/spec/run.py" else change()
    fake.status = "violated"                          # so that the line says what changed
    code, out = go(capsys, path)
    assert len(fake.calls) == 2, f"{item} changed and the spec was not run again"
    line = next(l for l in out.splitlines() if "changed since" in l)
    name = {"file helper": f"file {helper}.py", "file deep": f"file {deep}.py"}.get(item, item)
    assert name in line, line


def test_an_edit_within_the_second_and_of_the_same_length_is_seen_by_the_run(tmp_path, capsys):
    """CPython would take the old bytecode of the helper and of the spec's file, and the pass of it be kept for the new text."""
    helper, path = tmp_path / "same_second_helper.py", spec_file(tmp_path, """import same_second_helper as h

@spec("h", id="H-1")
def s(x: int):
    assert h.value() == 1
""")
    helper.write_text("def value():\n    return 1\n", encoding="utf-8")
    for f in (helper, path):
        py_compile.compile(str(f))
    stat = helper.stat()
    helper.write_text("def value():\n    return 2\n", encoding="utf-8")
    os.utime(helper, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    code, out = go(capsys, path, count=5, seed=None)
    assert code == 1 and "VIOLATED" in out, out
    stat = path.stat()
    path.write_text(path.read_text(encoding="utf-8").replace("== 1", "== 2"), encoding="utf-8")
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    code, out = go(capsys, path, count=5, seed=None)
    assert code == 0 and "tested only" in out, out


def test_a_file_the_spec_does_not_reach_does_not_run_it_again(tmp_path, capsys, fake):
    helper, deep, path = reached_chain(tmp_path)
    (tmp_path / "unrelated.py").write_text("X = 1\n", encoding="utf-8")
    go(capsys, path)
    _edit(tmp_path / "unrelated.py")
    go(capsys, path)
    assert len(fake.calls) == 1


def test_line_ends_of_a_checkout_do_not_change_the_fingerprint_and_a_non_ascii_file_works(tmp_path, capsys, fake):
    path = spec_file(tmp_path, '@spec("sentence with \u00e9 and \u4e2d", id="A-1")\ndef a(n: int):\n    assert n == n or n != n\n',
                     name="spec_\u00e9.py")
    go(capsys, path)
    assert b"\r" not in path.read_bytes()
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    code, out = go(capsys, path)
    assert code == 0 and len(fake.calls) == 1 and "kept" in out, (out, sorted(tmp_path.rglob("*")))


def test_a_kept_pass_of_a_spec_that_imports_only_the_listed_modules(tmp_path, capsys, fake):
    from typedpython.spec import kept
    names = sorted(kept.ALLOWED - {"typedpython", "typedpython.spec"})
    for n in names:
        __import__(n)                                 # the list names modules that exist
    imports = "".join(f"import {n}\n" for n in names) + "from collections.abc import Sequence\nfrom typing import Any\n"
    path = spec_file(tmp_path, imports + BODY)
    go(capsys, path)
    go(capsys, path)
    assert len(fake.calls) == 1
    assert {"math", "collections", "json", "re", "typedpython", "typedpython.spec"} <= kept.ALLOWED
    assert not {"os", "sys", "time", "random", "datetime", "pathlib", "socket", "subprocess", "threading", "importlib",
                "io", "platform", "tempfile", "uuid", "secrets", "builtins", "ctypes"} & kept.ALLOWED


# ---------- the reasons to run always ----------

STATIC = [
    ("import os", "imports os"),
    ("import random", "imports random"),
    ("import time", "imports time"),
    ("from datetime import datetime", "imports datetime"),
    ("import os.path", "imports os.path"),
    ("def f():\n    import socket\n    return socket", "imports socket"),                    # inside a function
    ("def f():\n    if 0:\n        from subprocess import run", "imports subprocess"),
    ("from typedpython import aot", "imports typedpython.aot"),
    ("x = exec", "uses exec"),
    ("x = eval", "uses eval"),
    ("x = compile", "uses compile"),
    ("x = __import__", "uses __import__"),
    ("def f(p):\n    return open(p)", "uses open"),
    ("x = input", "uses input"),
    ("def f(o):\n    return id(o)", "uses id"),
    ("x = globals", "uses globals"),
    ("x = vars", "uses vars"),
    ("x = __builtins__", "uses __builtins__"),
    ("def f(o, n):\n    return getattr(o, n)", "uses getattr with a name that is no literal"),
    ("def f(o, n):\n    setattr(o, n, 1)", "uses setattr with a name that is no literal"),
    ("def f(o):\n    return getattr(o, 'real' + 'name')", "uses getattr with a name that is no literal"),
]


@pytest.mark.parametrize("where", ["in the spec file", "in a reached file"])
@pytest.mark.parametrize("code,reason", STATIC, ids=[r for _, r in STATIC])
def test_a_reached_file_with_a_dynamic_use_or_an_unlisted_import_always_runs_with_the_reason(
        tmp_path, capsys, fake, code, reason, where):
    if where == "in the spec file":
        path = spec_file(tmp_path, code + "\n\n" + BODY)
    else:
        helper = unique("helper")
        (tmp_path / f"{helper}.py").write_text(code + "\n", encoding="utf-8")
        path = spec_file(tmp_path, f"import {helper}\n\n" + BODY)
    code_, first = go(capsys, path)
    code_, second = go(capsys, path)
    assert len(fake.calls) == 2, "the spec was kept"
    assert "always runs" in second and reason in second, second
    assert "kept" not in second


def test_a_literal_getattr_and_a_project_import_inside_a_function_are_fine(tmp_path, capsys, fake):
    helper = unique("helper")
    (tmp_path / f"{helper}.py").write_text("def g(o):\n    return getattr(o, 'real')\n", encoding="utf-8")
    path = spec_file(tmp_path, f"def f():\n    import {helper}\n    return {helper}\n\n" + BODY)
    go(capsys, path)
    go(capsys, path)
    assert len(fake.calls) == 1


def test_a_relative_import_inside_a_project_package_is_followed(tmp_path, capsys, fake):
    pkg = unique("pkg")
    (tmp_path / pkg).mkdir()
    (tmp_path / pkg / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / pkg / "sibling.py").write_text("X = 1\n", encoding="utf-8")
    (tmp_path / pkg / "mod.py").write_text("from . import sibling\nfrom .sibling import X\n", encoding="utf-8")
    path = spec_file(tmp_path, f"from {pkg} import mod\n\n" + BODY)
    go(capsys, path)
    go(capsys, path)
    assert len(fake.calls) == 1
    _edit(tmp_path / pkg / "sibling.py")
    fake.status = "violated"
    out = go(capsys, path)[1]
    assert len(fake.calls) == 2 and f"file {pkg}/sibling.py" in out and f"file {pkg}/__init__.py" not in out


def test_a_third_party_package_always_runs(tmp_path, capsys, fake):
    site = tmp_path / "site-packages"
    site.mkdir()
    (site / "thirdparty_xyz.py").write_text("X = 1\n", encoding="utf-8")
    sys.path.insert(0, str(site))
    try:
        path = spec_file(tmp_path, "import thirdparty_xyz\n\n" + BODY)
        go(capsys, path)
        out = go(capsys, path)[1]
    finally:
        sys.path.remove(str(site))
        sys.modules.pop("thirdparty_xyz", None)
    assert len(fake.calls) == 2 and "always runs" in out and "imports thirdparty_xyz" in out


def test_an_always_run_spec_is_not_kept_also_with_the_count_and_seed_of_the_entry(tmp_path, capsys, fake):
    path = spec_file(tmp_path, "import time\n\n" + BODY)
    for _ in range(3):
        go(capsys, path, count=10)
    assert len(fake.calls) == 3


# ---------- what only the run shows ----------

def counting(monkeypatch):
    real, calls = cli.run_spec, []
    monkeypatch.setattr(cli, "run_spec", lambda *a, **k: (calls.append(1), real(*a, **k))[1])
    return calls


def test_a_real_run_is_kept_and_does_not_start_a_child(tmp_path, capsys, monkeypatch):
    path = spec_file(tmp_path, '@spec("sorted", id="S-1")\ndef s(xs: list[int]):\n    assert sorted(sorted(xs)) == sorted(xs)\n')
    calls = counting(monkeypatch)
    code, out = go(capsys, path, count=20, seed=None)
    assert code == 0 and "tested only" in out and len(calls) == 1
    started = []
    real_popen = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: (started.append(a), real_popen(*a, **k))[1])
    code, out = go(capsys, path, count=20)
    assert code == 0 and len(calls) == 1 and not started and "kept" in out and "values tried" not in out


def test_a_project_file_only_the_run_shows_makes_the_spec_always_run(tmp_path, capsys, monkeypatch):
    # `fractions` is on the list and imports `numbers` by itself; the project has a file of that name, which the child finds
    # first on its path. The imports of the spec do not show it, the modules of the child do.
    (tmp_path / "numbers.py").write_text("class Number:\n    register = staticmethod(lambda cls: cls)\n\n\nclass Rational(Number):\n    pass\n", encoding="utf-8")
    path = spec_file(tmp_path, 'import fractions\n\n@spec("copies", id="C-1")\ndef c(xs: list[int]):\n    assert fractions.Fraction(1, 2).numerator == 1\n')
    calls = counting(monkeypatch)
    code, out = go(capsys, path, count=5)
    assert code == 0 and "always runs: the run reached numbers.py" in out
    code, out = go(capsys, path, count=5)
    assert len(calls) == 2 and "kept" not in out and "always runs: the run reached numbers.py" in out


def test_a_module_of_the_compiler_that_only_the_run_shows_makes_the_spec_always_run(tmp_path):
    store = kept.Store(tmp_path)
    plan = kept.Plan("A-1", "tested", {}, None, [])
    assert store._dynamic(plan, {"files": [str(kept.PACKAGE_DIR / "verify.py")]}) == "the run reached verify.py of the compiler"
    assert store._dynamic(plan, {"files": [str(kept.SPEC_DIR / "core.py"), str(kept.PACKAGE_DIR / "__init__.py")]}) is None
    plan.kind = "compiled aot"          # (every file of the package is in the fingerprint there)
    assert store._dynamic(plan, {"files": [str(kept.PACKAGE_DIR / "verify.py")]}) is None


def test_the_unit_of_a_dynamic_reach_is_the_project_only(tmp_path):
    from typedpython.spec import kept
    path = spec_file(tmp_path)
    store = kept.Store(kept.find_root(path))
    from typedpython.spec.collect import collect
    (s,) = collect([path])
    elsewhere = tmp_path.parent / "elsewhere_not_project.py"
    seen = {"files": [str(path), str(elsewhere), os.__file__, kept.__file__], "audit": []}
    plan = store.plan(s)
    store.record(plan, Result("A-1", "tested", 5, 1, {}, None, [], "", seen), 5)
    assert plan.always is None and store.answer(plan, 5, False) is not None
    plan2 = store.plan(s)
    seen["files"].append(str(tmp_path / "other_project_file.py"))
    (tmp_path / "other_project_file.py").write_text("X = 1\n", encoding="utf-8")
    store.record(plan2, Result("A-1", "tested", 5, 1, {}, None, [], "", seen), 5)
    assert plan2.always == "the run reached other_project_file.py, which the imports do not show"


OPENS = '''
def _builtins():
    b = (lambda: 0).__globals__["__builtins__"]
    return b if isinstance(b, dict) else b.__dict__

@spec("does something", id="D-1")
def d(n: int):
    %s
'''


@pytest.mark.parametrize("action,reason", [
    ('_builtins()["open"](%r, "rb").close()' % os.devnull, "the run opened"),
    ('_builtins()["__import__"]("socket").socket().close()', "the run used socket.__new__"),
    ('_builtins()["__import__"]("os").system("exit 0")', "the run used os.system"),
    ('_builtins()["__import__"]("subprocess").run(["%s", "-c", "pass"])' % sys.executable.replace("\\", "\\\\"),
     "the run used subprocess.Popen"),
    ('_builtins()["__import__"]("ctypes").CDLL(None)', "the run used ctypes.dlopen"),
], ids=["open", "socket", "system", "subprocess", "dlopen"])
def test_the_audit_hook_of_the_child_makes_the_spec_always_run(tmp_path, capsys, monkeypatch, action, reason):
    if "CDLL" in action and os.name != "posix":
        pytest.skip("CDLL(None) is a posix call")
    path = spec_file(tmp_path, OPENS % action)
    calls = counting(monkeypatch)
    code, out = go(capsys, path, count=3)
    assert code == 0 and f"always runs: {reason}" in out, out
    go(capsys, path, count=3)
    assert len(calls) == 2


def test_reading_python_source_in_the_run_is_no_reason(tmp_path, capsys, monkeypatch):
    path = spec_file(tmp_path, 'import json, re\n\n@spec("j", id="J-1")\ndef j(xs: list[int]):\n'
                               '    assert json.loads(json.dumps(xs)) == xs and re.compile("a")\n')
    calls = counting(monkeypatch)
    go(capsys, path, count=5)
    code, out = go(capsys, path, count=5)
    assert len(calls) == 1 and "always runs" not in out and "kept" in out


# ---------- the compiled half ----------

@pytest.fixture
def compiled(tmp_path, monkeypatch, fake):
    from typedpython import spec_compiled
    counter = []

    def run_compiled(spec, mode="aot", *, seed=None, count=200, timeout=10.0, replay=None, compiler=None, harness=None):
        counter.append(mode)
        return Result(spec.id, "tested", count, seed or 3, {}, None, [], "same outcome in both")

    monkeypatch.setattr(spec_compiled, "run_compiled", run_compiled)
    state = {"version": "cc 1.0", "flags": "-O2"}
    monkeypatch.setattr(spec_compiled, "_cc_version", lambda: state["version"])
    monkeypatch.setattr(spec_compiled, "_cc_flags", lambda: state["flags"])
    package = tmp_path / "package"
    (package / "runtime").mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "module.py").write_text("X = 1\n", encoding="utf-8")
    (package / "runtime" / "tp_runtime.h").write_text("#define X 1\n", encoding="utf-8")
    from typedpython.spec import kept
    monkeypatch.setattr(kept, "PACKAGE_DIR", package)
    return spec_compiled, counter, state, package


def comp(module, capsys, path, mode="aot", **kw):
    code = module.cli_run(ns(path, compiled=mode, **kw))
    return code, capsys.readouterr().out


def test_a_compiled_pass_is_an_entry_of_its_own_and_is_kept(tmp_path, capsys, compiled, fake):
    module, counter, state, package = compiled
    path = spec_file(tmp_path)
    go(capsys, path)                                  # the plain pass
    code, out = comp(module, capsys, path)
    assert code == 0 and len(fake.calls) == 1 and counter == ["aot"] and "kept" not in out   # CPython kept, compiled ran
    code, out = comp(module, capsys, path)
    assert code == 0 and len(fake.calls) == 1 and counter == ["aot"] and "kept" in out
    assert sorted(results(tmp_path)["specs"]["A-1"]) == ["compiled aot", "tested"]


@pytest.mark.parametrize("change,name", [
    (lambda c: c[3].joinpath("module.py").write_text("X = 2\n", encoding="utf-8"), "typedpython/module.py"),
    (lambda c: c[3].joinpath("runtime", "tp_runtime.h").write_text("#define X 2\n", encoding="utf-8"),
     "typedpython/runtime/tp_runtime.h"),
    (lambda c: c[3].joinpath("new.py").write_text("Y = 1\n", encoding="utf-8"), "typedpython/new.py"),
    (lambda c: c[2].update(version="cc 2.0"), "c compiler version"),
    (lambda c: c[2].update(flags="-O3"), "c flags"),
], ids=["package py", "package h", "new file", "compiler version", "compiler flags"])
def test_an_item_of_the_compiled_fingerprint_that_changes_runs_the_compiled_spec_again(
        tmp_path, capsys, compiled, fake, change, name):
    module, counter, state, package = compiled
    path = spec_file(tmp_path)
    comp(module, capsys, path)
    comp(module, capsys, path)
    assert counter == ["aot"] and len(fake.calls) == 1
    change(compiled)
    code, out = comp(module, capsys, path)
    assert counter == ["aot", "aot"], f"{name} changed and the compiled spec was not run again"
    assert len(fake.calls) == 1, "the plain pass does not depend on the compiler"


def test_another_mode_is_another_entry(tmp_path, capsys, compiled, fake):
    module, counter, state, package = compiled
    path = spec_file(tmp_path)
    comp(module, capsys, path, "aot")
    comp(module, capsys, path, "module")
    comp(module, capsys, path, "aot")
    comp(module, capsys, path, "module")
    assert counter == ["aot", "module"]


def test_a_compiler_of_another_tree_is_never_kept(tmp_path, capsys, compiled, fake):
    module, counter, state, package = compiled
    path = spec_file(tmp_path)
    for _ in range(2):
        comp(module, capsys, path, compiler=tmp_path)
    assert counter == ["aot", "aot"]


def test_a_spec_that_always_runs_always_runs_compiled_too(tmp_path, capsys, compiled, fake):
    module, counter, state, package = compiled
    path = spec_file(tmp_path, "import time\n\n" + BODY)
    for _ in range(2):
        comp(module, capsys, path)
    assert counter == ["aot", "aot"]


# ---------- the pytest plugin ----------

def pytest_run(tmp_path, *args):
    return subprocess.run([sys.executable, "-B", "-m", "pytest", "-p", "no:cacheprovider", "-p",
                           "typedpython.spec.pytest_plugin", "--rootdir", str(tmp_path), "-c", os.devnull, *args],
                          capture_output=True, text=True, cwd=tmp_path, env={**os.environ, "PYTHONPATH": SRC})


def test_the_plugin_uses_kept_results_only_with_the_option(tmp_path):
    (tmp_path / "test_sortspec.py").write_text(HEAD + '\n@spec("sorted", id="K-1")\ndef k(xs: list[int]):\n'
                                           '    assert sorted(sorted(xs)) == sorted(xs)\n', encoding="utf-8")
    off = pytest_run(tmp_path, "--spec-count", "10")
    assert off.returncode == 0 and "1 passed" in off.stdout
    assert not (tmp_path / ".typedpython-spec").exists()
    first = pytest_run(tmp_path, "--spec-count", "10", "--spec-kept")
    assert first.returncode == 0 and "1 passed" in first.stdout and "spec kept" not in first.stdout
    assert (tmp_path / ".typedpython-spec" / "results.json").is_file()
    second = pytest_run(tmp_path, "--spec-count", "10", "--spec-kept")
    assert second.returncode == 0 and "1 passed" in second.stdout and "1 spec kept" in second.stdout
    again = pytest_run(tmp_path, "--spec-count", "10")
    assert "spec kept" not in again.stdout


def test_the_plugin_does_not_keep_a_violation(tmp_path):
    (tmp_path / "test_bad.py").write_text(HEAD + '\n@spec("small", id="K-2")\ndef k(n: int):\n    assert n < 1000\n',
                                          encoding="utf-8")
    for _ in range(2):
        r = pytest_run(tmp_path, "--spec-seed", "1", "--spec-kept")
        assert r.returncode == 1 and "1 failed" in r.stdout and "spec kept" not in r.stdout
