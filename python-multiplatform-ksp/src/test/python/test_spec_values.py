"""@spec values (SPEC N-18, #736): every type, edge values first, determinism, the encoding of choices."""
import dataclasses
import math
import os
import subprocess
import sys
import textwrap

import pytest

from typedpython.spec.values import Choices, SpecTypeError, draw, parameters

SRC = os.path.join(os.path.dirname(__file__), "..", "..", "main", "python")


@dataclasses.dataclass
class Point:
    x: int
    y: float


@dataclasses.dataclass
class Line:
    a: Point
    b: Point | None
    tags: list[str]


def values(t, n=60, **kw):
    return [draw(t, Choices(seed=f"s:{i}", run=i, **kw)) for i in range(n)]


def edge_values(t, n=40):
    return values(t, n, edge_runs=n)


def same(a, b):
    return repr(a) == repr(b)


TYPES = [int, float, bool, str, bytes, list[int], list[list[str]], dict[str, int], dict[int, list[float]],
         tuple[int, str], tuple[int, ...], tuple[()], int | None, str | int | None, list[int | None], Point, Line,
         list[Point], tuple[bool, float, bytes]]


@pytest.mark.parametrize("t", TYPES, ids=repr)
def test_every_type_draws_its_type_and_replays(t):
    for mode in (0, 40):
        for i in range(30):
            ch = Choices(seed=f"t:{i}", run=i, edge_runs=mode)
            v = draw(t, ch)
            again = draw(t, Choices(replay=ch.chosen))
            assert same(v, again)
    if t in (int, float, bool, str, bytes):
        assert all(type(v) is t for v in values(t))
    if t == dict[str, int]:
        assert all(isinstance(k, str) and type(x) is int for v in values(t) for k, x in v.items())
    if t is tuple[int, str]:
        assert all(type(v) is tuple and len(v) == 2 and type(v[0]) is int and type(v[1]) is str for v in values(t))
    if t is Line:
        assert all(type(v.a) is Point and type(v.tags) is list for v in values(t))


@pytest.mark.parametrize("t,simplest", [(int, 0), (float, 0.0), (bool, False), (str, ""), (bytes, b""), (list[int], []),
                                        (dict[str, int], {}), (int | None, None), (tuple[int, ...], ()),
                                        (Point, Point(0, 0.0))], ids=repr)
def test_choice_zero_and_an_exhausted_replay_mean_the_simplest_value(t, simplest):
    assert draw(t, Choices(replay=[])) == simplest
    assert draw(t, Choices(replay=[0] * 20)) == simplest


def test_int_edges():
    got = set(edge_values(int))
    for v in (0, 1, -1, 2**31 - 1, 2**31, -2**31, -2**31 - 1, 2**32, 2**63 - 1, 2**63, -2**63, -2**63 - 1, 2**64,
              10**30):
        assert v in got


def test_float_edges():
    got = edge_values(float)
    assert any(math.isnan(v) for v in got)
    assert {math.inf, -math.inf} <= set(got)
    assert any(v == 0 and math.copysign(1, v) < 0 for v in got)
    assert any(v == 0 and math.copysign(1, v) > 0 for v in got)
    assert 5e-324 in got and sys.float_info.max in got


def test_str_edges_and_no_lone_surrogate():
    got = edge_values(str)
    assert "" in got and any("\0" in s for s in got) and any(ord(c) > 0xFFFF for s in got for c in s)
    for s in values(str, 1500):
        s.encode("utf-8")  # a lone surrogate would raise


def test_container_edges():
    got = edge_values(list[int])
    assert [] in got and any(len(v) == 1 for v in got)
    assert any(len(v) >= 2 and len(set(v)) == 1 for v in got)  # repeated equal elements
    assert {} in edge_values(dict[int, int])
    assert None in edge_values(int | None) and any(v is not None for v in edge_values(int | None))


def test_several_parameters_get_edges_without_the_product():
    runs = 40
    triples = []
    for i in range(runs):
        ch = Choices(seed=f"m:{i}", run=i, edge_runs=runs)
        triples.append(tuple(draw(int, ch) for _ in range(3)))
    for column in range(3):
        assert len({t[column] for t in triples}) >= 18  # every parameter walks through its edge list
    assert len(set(triples)) <= runs  # and the runs are 40, not 23 ** 3


def test_same_seed_same_values():
    t = Line
    assert same(values(t, 30), values(t, 30))
    assert not same(values(t, 30), [draw(t, Choices(seed=f"other:{i}", run=i)) for i in range(30)])


def test_values_do_not_depend_on_hash_randomisation():
    code = textwrap.dedent("""
        import sys
        from typedpython.spec.values import Choices, draw
        t = dict[str, list[int | None]]
        print([draw(t, Choices(seed=f"s:{i}", run=i, edge_runs=10)) for i in range(60)])
        print([draw(tuple[str, bytes, float], Choices(seed=f"s:{i}", run=i)) for i in range(60)])
    """)
    outs = [subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, check=True,
                           env={**os.environ, "PYTHONPATH": SRC, "PYTHONHASHSEED": h}).stdout for h in ("1", "12345")]
    assert outs[0] == outs[1] and len(outs[0]) > 1000


def test_parameters():
    def f(a: int, b: list[str] | None, *, c: Point) -> None: ...
    assert list(parameters(f)) == ["a", "b", "c"]


def test_missing_type_names_the_parameter():
    def f(n: int, xs) -> None: ...
    with pytest.raises(SpecTypeError, match="parameter 'xs' of .*has no type"):
        parameters(f)


def test_unsupported_types_name_the_parameter():
    def f(ok: int, s: set[int]) -> None: ...
    def g(*args: int) -> None: ...
    def h(line: Line, odd: dict[str, object]) -> None: ...
    with pytest.raises(SpecTypeError, match="parameter 's' of .*set"):
        parameters(f)
    with pytest.raises(SpecTypeError, match="parameter 'args'"):
        parameters(g)
    with pytest.raises(SpecTypeError, match="parameter 'odd'"):
        parameters(h)


def test_a_dataclass_field_of_unsupported_type_is_named():
    @dataclasses.dataclass
    class Bad:
        x: int
        s: set[int]

    def f(b: Bad) -> None: ...
    with pytest.raises(SpecTypeError, match="parameter 'b'.*field 's' of Bad"):
        parameters(f)


def test_the_spec_package_imports_only_the_standard_library_and_no_other_typedpython_module():
    code = textwrap.dedent("""
        import sys
        before = set(sys.modules)
        import typedpython.spec
        import typedpython.spec.cli
        import typedpython.spec.kept
        import typedpython.spec.registry
        new = set(sys.modules) - before
        foreign = sorted(m for m in new if m.split(".")[0] not in sys.stdlib_module_names
                         and not (m == "typedpython" or m.startswith("typedpython.spec")))
        other = sorted(m for m in new if m.startswith("typedpython") and not (m == "typedpython" or m.startswith("typedpython.spec")))
        print(foreign, other, "pytest" in sys.modules)
    """)
    out = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, check=True,
                         env={**os.environ, "PYTHONPATH": SRC}).stdout.strip()
    assert out == "[] [] False"
