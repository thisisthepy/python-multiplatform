"""What a first `@spec` of a project meets (issue #775): imports, `assume` and a counterexample that is easy to read. SPEC N-18."""
from __future__ import annotations

import pytest

from typedpython.__main__ import main
from typedpython.spec import assume
from typedpython.spec.engine import explore

PRICES = """import math


def split(total: int, people: int) -> list[int]:
    share = total // people
    return [share + 1] * (total % people) + [share] * (people - total % people)


def root(n: int) -> float:
    return math.sqrt(n)
"""
SPEC = """from typedpython.spec import assume, spec

from prices import split


@spec("the shares add up to the total", id="SPLIT-1")
def adds_up(total: int, people: int) -> None:
    assume(total >= 0 and 1 <= people <= 50)
    shares = split(total, people)
    assert sum(shares) == total


@spec("a text never holds the same letter twice in a row", id="TEXT-1")
def no_pair(text: str) -> None:
    for i in range(1, len(text)):
        assert text[i] != text[i - 1]
"""


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / "prices.py").write_text(PRICES, encoding="utf-8")
    (tmp_path / "spec_prices.py").write_text(SPEC, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_as_many_values_as_asked_where_assume_leaves_out_most(project, capsys, seed):
    assert main(["spec", "spec_prices.py", "SPLIT-1", "--seed", str(seed)]) == 0
    assert "200 values tried, " in capsys.readouterr().out


@pytest.mark.parametrize("seed", [1, 2, 3, 4])
def test_two_equal_elements_are_shrunk_together(project, capsys, seed):
    assert main(["spec", "spec_prices.py", "TEXT-1", "--seed", str(seed)]) == 1
    assert "text = 'aa'" in capsys.readouterr().out


def test_the_compiled_program_has_the_modules_that_the_spec_imports(project, capsys):
    assert main(["spec", "--compiled", "spec_prices.py", "SPLIT-1", "--count", "40"]) == 0
    out = capsys.readouterr().out
    assert "not compiled" not in out and "40 values, the same outcome" in out


def test_few_values_are_said():
    calls = []

    def seldom(n: int) -> None:
        calls.append(n)
        assume(len(calls) <= 5)

    out = explore(seldom, seed=1, count=20)
    assert out.status == "tested" and out.valid == 5 and out.detail.startswith("5 values tried of the 20 asked for, ")
