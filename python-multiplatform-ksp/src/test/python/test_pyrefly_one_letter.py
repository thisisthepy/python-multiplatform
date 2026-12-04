"""pyrefly 1.3.2 cannot write its type report for a top-level module named with one letter on Windows (the report
file `m:<id>.json` is a path on drive M:), so `pyrefly.run` checks a copy under a longer name there and maps every
path, name and type back. The mapping is exercised on every platform by forcing the Windows branch."""
from pathlib import Path

from typedpython import pyrefly

SRC = '''class P:
    def __init__(self, x: int) -> None:
        self.x = x


def f(n: int) -> P:
    p = P(n)
    y = p
    return y


z: int = "no"
'''


def _check(tmp_path: Path) -> pyrefly.Report:
    m = tmp_path / "m.py"
    m.write_text(SRC)
    return pyrefly.run([m])


def test_the_alias_report_is_the_report_of_the_module(tmp_path, monkeypatch):
    plain = _check(tmp_path)
    monkeypatch.setattr(pyrefly, "_WINDOWS", True)
    aliased = _check(tmp_path)
    m = str((tmp_path / "m.py").resolve())
    assert [(e.path, e.line, e.kind, e.message) for e in aliased.errors] == [(e.path, e.line, e.kind, e.message) for e in plain.errors]
    assert aliased.errors and aliased.errors[0].path == m
    assert aliased.expression_types == plain.expression_types and m in aliased.expression_types
    assert not any(pyrefly._ALIAS in e.message for e in aliased.errors)


def test_a_one_letter_package_is_checked_under_a_longer_name(tmp_path, monkeypatch):
    """`m/__init__.py` is module `m` too, so its report file is `m:<id>.json` as well; the package is copied whole so
    its relative imports still resolve."""
    pkg = tmp_path / "m"
    pkg.mkdir()
    init = pkg / "__init__.py"
    init.write_text("from .x import P\n\n\ndef f(n: int) -> P:\n    return P(n)\n\n\nz: int = \"no\"\n")
    (pkg / "x.py").write_text(SRC.split("\n\n\ndef f")[0] + "\n")
    plain = pyrefly.run([init])
    monkeypatch.setattr(pyrefly, "_WINDOWS", True)
    original = str(init.resolve())
    (tmp_path / "probe").mkdir()
    assert list(pyrefly._one_letter_aliases([original], tmp_path / "probe").values()) == [original]
    aliased = pyrefly.run([init])
    assert [(e.path, e.line, e.kind, e.message) for e in aliased.errors] == [(e.path, e.line, e.kind, e.message) for e in plain.errors]
    assert aliased.errors and aliased.errors[0].path == original
    assert aliased.expression_types == plain.expression_types and original in aliased.expression_types
