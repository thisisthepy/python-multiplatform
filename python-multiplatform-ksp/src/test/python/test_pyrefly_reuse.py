"""#716: the same input starts no second pyrefly process, any change of it does, and the report writes no copy of the
bundled stubs. A project build checks its changed modules in one run."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from typedpython import gate, pipeline, pyrefly

SOURCE = "from helper import size\n\n\ndef f(a: int) -> str:\n    b = size(a)\n    return b\n"
HELPER = "def size(n: int) -> int:\n    return n\n"


@pytest.fixture
def started(monkeypatch):
    """The commands `pyrefly` starts, with no result kept from another test."""
    monkeypatch.setattr(pyrefly, "_cache", type(pyrefly._cache)())
    commands: list[list[str]] = []
    real = subprocess.run

    def run(argv, *args, **kwargs):
        commands.append(argv)
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(pyrefly.subprocess, "run", run)
    return commands


def _project(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "helper.py").write_text(HELPER)
    (directory / "main.py").write_text(SOURCE)
    return directory / "main.py"


def _plain(report: pyrefly.Report):
    return [(Path(e.path).name, e.line, e.column, e.kind, e.message) for e in report.errors], report.expression_spans


def test_the_same_input_starts_no_process(tmp_path, started):
    main = _project(tmp_path)
    first = pyrefly.run([main])
    files = pyrefly.stats["report_files"]
    second = pyrefly.run([main])
    assert len(started) == 1 and pyrefly.stats["report_files"] == files
    assert second == first and [e.kind for e in first.errors] == ["bad-return"]
    second.errors.clear()                                   # a caller cannot change what is kept
    assert pyrefly.run([main]) == first


def test_a_copy_in_another_directory_gets_its_own_paths(tmp_path, started):
    a, b = _project(tmp_path / "a"), _project(tmp_path / "b")
    first, second = pyrefly.run([a]), pyrefly.run([b])
    assert len(started) == 1
    assert _plain(first)[0] == _plain(second)[0]
    assert [e.path for e in second.errors] == [str(b.resolve())]
    assert second.expression_spans[str(b.resolve())] == first.expression_spans[str(a.resolve())]


@pytest.mark.parametrize("change", ["file", "dependency", "new module", "removed module"])
def test_a_change_of_the_source_runs_again(tmp_path, started, change):
    main = _project(tmp_path)
    before = pyrefly.run([main])
    if change == "file":
        main.write_text(SOURCE.replace("-> str", "-> int"))
    elif change == "dependency":
        (tmp_path / "helper.py").write_text(HELPER.replace("-> int:\n    return n", "-> str:\n    return str(n)"))
    elif change == "new module":
        (tmp_path / "helper.pyi").write_text("def size(n: int) -> str: ...\n")       # a stub goes before the source
    else:
        (tmp_path / "helper.py").unlink()
    after = pyrefly.run([main])
    assert len(started) == 2
    assert [e.kind for e in before.errors] == ["bad-return"]
    assert [e.kind for e in after.errors] == (["missing-import"] if change == "removed module" else [])


def test_a_change_of_what_is_around_runs_again(tmp_path, started, monkeypatch):
    main = _project(tmp_path / "p")
    pyrefly.run([main])
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    (stubs / "helper.pyi").write_text("def size(n: int) -> str: ...\n")
    assert pyrefly.run([main], [stubs]).errors == []        # another search path
    assert len(started) == 2
    (stubs / "helper.pyi").write_text("def size(n: int) -> float: ...\n")
    assert len(pyrefly.run([main], [stubs]).errors) == 1    # another stub
    assert len(started) == 3
    monkeypatch.setattr(pyrefly.importlib.metadata, "version", lambda name: "0.0.0")
    pyrefly.run([main])                                     # another pyrefly
    assert len(started) == 4
    monkeypatch.setattr(pyrefly, "ANY_LEAK_KINDS", pyrefly.ANY_LEAK_KINDS[:-1])
    pyrefly.run([main])                                     # another config
    assert len(started) == 5
    builtin = tmp_path / "builtin"
    builtin.mkdir()
    (builtin / "__builtins__.pyi").write_text("def compiled(f: object) -> object: ...\n")
    monkeypatch.setattr(pyrefly, "BUILTIN_STUBS", builtin)
    pyrefly.run([main])                                     # another builtin stub
    assert len(started) == 6


def test_an_installed_module_that_changes_runs_again(tmp_path, started, monkeypatch):
    main = _project(tmp_path)
    pyrefly.run([main])
    [kept] = pyrefly._cache.values()
    installed = tmp_path / "elsewhere"
    installed.write_text("1")
    kept.outside[str(installed)] = pyrefly._stamp(str(installed))
    pyrefly.run([main])
    assert len(started) == 1
    os.utime(installed, ns=(1, 1))
    pyrefly.run([main])
    assert len(started) == 2


@pytest.mark.parametrize("why", ["too large", "a link"])
def test_an_input_that_cannot_be_told_in_full_is_not_kept(tmp_path, started, monkeypatch, why):
    main = _project(tmp_path / "p")
    if why == "too large":
        monkeypatch.setattr(pyrefly, "_TREE_LIMIT", 1)
    else:
        try:
            (tmp_path / "p" / "linked").symlink_to(tmp_path, target_is_directory=True)
        except OSError:
            pytest.skip("no links here")
    pyrefly.run([main])
    pyrefly.run([main])
    assert len(started) == 2


@pytest.mark.skipif(sys.platform == "win32", reason="the report's names need its index there")
def test_the_report_has_no_stub_copies_and_the_same_content(tmp_path, started, monkeypatch):
    main = _project(tmp_path)
    before = pyrefly.stats["report_files"]
    short = pyrefly.run([main])
    assert len(started) == 1                                # stopped where it should, so not run again
    assert pyrefly.stats["report_files"] - before < 1000
    pyrefly._cache.clear()
    monkeypatch.setattr(pyrefly, "_stopped_at_stub_copy", lambda result, report_dir: False)
    full = pyrefly.run([main])
    assert len(started) == 3
    assert _plain(short) == _plain(full)
    assert sorted(map(repr, short.any_expressions)) == sorted(map(repr, full.any_expressions))


def test_a_project_is_checked_in_one_run(tmp_path, started, monkeypatch):
    checks: list[int] = []
    real = gate.check

    def check(paths, *args, **kwargs):
        checks.append(len(paths))
        return real(paths, *args, **kwargs)

    monkeypatch.setattr(gate, "check", check)
    sources = []
    for name in "one", "two", "three":
        p = tmp_path / "src" / f"{name}.py"
        p.parent.mkdir(exist_ok=True)
        p.write_text(f"def {name}(a: int) -> int:\n    return a + 1\n")
        sources.append(p)
    pipeline.generate_project(sources, tmp_path / "src", tmp_path / "cache")
    assert checks == [3]
    sources[1].write_text("def two(a: int) -> int:\n    return a + 2\n")
    pipeline.generate_project(sources, tmp_path / "src", tmp_path / "cache")
    assert checks == [3, 1]                                 # the changed one alone
    sources[0].write_text("def one(a: int) -> int:\n    return a + 3\n")
    sources[2].write_text("def three(a: int) -> str:\n    return a\n")
    with pytest.raises(pipeline.CompileError) as raised:
        pipeline.generate_project(sources, tmp_path / "src", tmp_path / "cache")
    assert checks == [3, 1, 2]
    text = str(raised.value)
    assert text.startswith("three.py does not pass the gate") and "bad-return" in text and "one.py" not in text
