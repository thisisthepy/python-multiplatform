"""The @spec pytest plugin (SPEC N-18, #736): run in a child pytest on files written here."""
import os
import subprocess
import sys
import textwrap

SRC = os.path.join(os.path.dirname(__file__), "..", "..", "main", "python")
HEAD = "from typedpython.spec import spec, assume\n"


def pytest_run(tmp_path, *args):
    return subprocess.run([sys.executable, "-B", "-m", "pytest", "-p", "no:cacheprovider", "-p",
                           "typedpython.spec.pytest_plugin", "--rootdir", str(tmp_path), "-c", os.devnull, *args],
                          capture_output=True, text=True, cwd=tmp_path, env={**os.environ, "PYTHONPATH": SRC})


def test_a_spec_is_a_test_item_and_a_violation_is_a_failure_with_values_and_replay(tmp_path):
    (tmp_path / "test_plain.py").write_text(HEAD + textwrap.dedent('''
        def test_normal():
            assert 1 + 1 == 2

        @spec("sorted", id="SORT-2")
        def decreasing(xs: list[int]):
            assert xs == sorted(xs)

        @spec("fine", id="SORT-1")
        def fine(xs: list[int]):
            assert sorted(xs) == sorted(sorted(xs))
    '''))
    r = pytest_run(tmp_path, "--spec-seed", "1", "-v")
    out = r.stdout
    assert r.returncode == 1 and "1 failed, 2 passed" in out
    assert "test_plain.py::SORT-2 FAILED" in out and "test_plain.py::SORT-1 PASSED" in out
    assert "xs = [1, 0]" in out and "seed: 1" in out
    assert "replay: typedpython spec test_plain.py SORT-2 --value" in out


def test_spec_files_are_collected_and_unwritten_specs_are_counted_apart(tmp_path):
    (tmp_path / "spec_thing.py").write_text(HEAD + textwrap.dedent('''
        @spec("a", id="T-1")
        def a(n: int):
            assert n == n or n != n

        @spec("not yet", id="T-2")
        def b(n: int): ...

        @spec("not yet either", id="T-3")
        def c(n: int):
            """later"""
    '''))
    (tmp_path / "thing_spec.py").write_text(HEAD + '@spec("z", id="Z-1")\ndef z(n: int):\n    assert True\n')
    r = pytest_run(tmp_path)
    out = r.stdout
    assert r.returncode == 0 and "2 unwritten" in out and "2 passed" in out and "skipped" not in out
    assert "unwritten specs" in out and "spec_thing.py::T-2" in out and "spec_thing.py::T-3" in out


def test_timeout_and_no_value_fail_with_a_reason(tmp_path):
    (tmp_path / "spec_bad.py").write_text(HEAD + textwrap.dedent('''
        @spec("endless", id="E-1")
        def endless(n: int):
            while True:
                pass

        @spec("vacuous", id="E-2")
        def vacuous(n: int):
            assume(n > 3 and n < 2)
    '''))
    r = pytest_run(tmp_path, "--spec-timeout", "0.5")
    assert r.returncode == 1 and "2 failed" in r.stdout
    assert "timeout: no answer in 0.5 s" in r.stdout and "n = 0" in r.stdout
    assert "no value meets the assumptions" in r.stdout and "2000 tries" in r.stdout


def test_the_package_itself_does_not_import_pytest():
    code = "import sys\nimport typedpython.spec, typedpython.spec.cli\nprint('pytest' in sys.modules)"
    out = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True,
                         env={**os.environ, "PYTHONPATH": SRC}).stdout.strip()
    assert out == "False"
