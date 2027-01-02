"""@spec runner (SPEC N-18, #736): statuses, shrinking, the bugs of design 13, traps, collect, the command line."""
import dataclasses
import os
import statistics
import subprocess
import sys
import textwrap

import pytest

from typedpython.spec import SpecError, collect, run_spec
from typedpython.spec.engine import explore
from typedpython.spec.values import SpecTypeError

SRC = os.path.join(os.path.dirname(__file__), "..", "..", "main", "python")
ENV = {**os.environ, "PYTHONPATH": SRC}


@pytest.fixture(autouse=True)
def root_here(tmp_path):
    (tmp_path / ".git").mkdir()     # the command keeps results in the root it finds; not in the repository of this test


def write(tmp_path, name, body):
    path = tmp_path / name
    path.write_text("from typedpython.spec import spec, assume\n" + textwrap.dedent(body))
    return path


def one(tmp_path, body, **kw):
    (s,) = collect([write(tmp_path, "one_spec.py", body)])
    return run_spec(s, **kw)


# ---------- shrinking: the minimum is reached ----------

@dataclasses.dataclass
class P:
    x: int
    y: int


@dataclasses.dataclass
class Q:
    p: P
    name: str


def c_sorted(xs: list[int]): assert xs == sorted(xs)
def c_thousand(n: int): assert n < 1000
def c_nested(xss: list[list[int]]): assert not any(len(x) >= 2 for x in xss)
def c_string(s: str): assert "a" not in s
def c_long_string(s: str): assert len(s) < 3
def c_dataclass(p: P): assert p.x + p.y < 10
def c_union(x: int | None): assert x is None or x < 5
def c_tuple(t: tuple[int, str]): assert not (t[0] > 3 and t[1])
def c_bools(a: bool, b: bool): assert not (a and b)
def c_bytes(bs: bytes): assert 255 not in bs
def c_duplicates(xs: list[int]): assert len(set(xs)) == len(xs)
def c_i64(n: int): assert n < 2**63
def c_nested_dc(q: Q): assert q.p.x < 3 or q.name == ""
def c_sum(xs: list[int]): assert sum(xs) < 100
def c_emoji(s: str): assert "\U0001F600" not in s
def c_modulo(n: int): assert n % 7 != 3 or n < 0
def c_two_strings(xs: list[str]): assert len(xs) < 2 or xs[0] <= xs[1]


@pytest.mark.parametrize("function,expected", [
    (c_sorted, {"xs": "[1, 0]"}), (c_thousand, {"n": "1000"}), (c_nested, {"xss": "[[0, 0]]"}),
    (c_string, {"s": "'a'"}), (c_long_string, {"s": "'aaa'"}), (c_dataclass, {"p": "P(x=0, y=10)"}),
    (c_union, {"x": "5"}), (c_tuple, {"t": "(4, 'a')"}), (c_bools, {"a": "True", "b": "True"}),
    (c_bytes, {"bs": "b'\\xff'"}), (c_duplicates, {"xs": "[0, 0]"}), (c_i64, {"n": str(2**63)}),
    (c_nested_dc, {"q": "Q(p=P(x=3, y=0), name='a')"}), (c_sum, {"xs": "[100]"}), (c_emoji, {"s": "'\U0001F600'"}),
    (c_modulo, {"n": "3"}), (c_two_strings, {"xs": "['a', '']"}),
], ids=lambda x: x.__name__ if callable(x) else "")
def test_shrinking_reaches_the_minimum_for_every_seed(function, expected):
    for seed in range(6):
        out = explore(function, seed=seed, count=200)
        assert out.status == "violated" and out.arguments == expected, (seed, out)


def test_the_shrunk_choices_replay_to_the_same_failure():
    out = explore(c_dataclass, seed=1)
    again = explore(c_dataclass, seed=99, replay=out.choices)
    assert again.status == "violated" and again.arguments == out.arguments and again.error == out.error


# ---------- the bugs of design section 13 (experiment specs.py) ----------

I64 = (-9223372036854775807 - 1, 9223372036854775807)


def exit_bug2(code):  # only the low 8 bits
    return code & 255 if I64[0] <= code <= I64[1] else 255


def exit_bug1(code):  # beyond 64 bits: the wrong status
    if I64[0] <= code <= I64[1]:
        v = code & 4294967295
        return v - 4294967296 if v >= 2147483648 else v
    return 255


def exit_ok(code):
    if I64[0] <= code <= I64[1]:
        v = code & 4294967295
        return v - 4294967296 if v >= 2147483648 else v
    return -1


def make_exit_spec(status):
    def exit_spec(code: int) -> None:
        got = status(code)
        if I64[0] <= code <= I64[1]:
            assert (got - code) % 4294967296 == 0 and -2147483648 <= got <= 2147483647
        else:
            assert got == -1
    return exit_spec


def convert(t):
    if t != t:
        raise ValueError("Invalid value NaN (not a number)")
    if t >= 9223372036.0:
        raise OverflowError("timestamp out of range")
    return True


def wait_bug3(t):
    return False if not (t > 0.0) else convert(t)


def wait_ok(t):
    return False if t <= 0.0 else convert(t)


def make_wait_spec(wait):
    def wait_spec(t: float) -> None:
        from typedpython.spec import assume
        assume(t != t)
        try:
            wait(t)
            assert False
        except ValueError:
            pass
    return wait_spec


BUGS = {"bug 1": make_exit_spec(exit_bug1), "bug 2": make_exit_spec(exit_bug2), "bug 3": make_wait_spec(wait_bug3)}
TRIES: dict[str, list[int]] = {}


@pytest.mark.parametrize("name", list(BUGS))
def test_bugs_are_found_with_a_count_of_200_for_every_one_of_20_seeds(name):
    outs = [explore(BUGS[name], seed=s, count=200) for s in range(20)]
    assert [o.status for o in outs] == ["violated"] * 20
    TRIES[name] = [o.tries for o in outs]
    print(f"{name}: tries until found, median {statistics.median(TRIES[name])}, max {max(TRIES[name])}")
    assert max(TRIES[name]) <= 60  # the edge values come first


def test_the_corrected_versions_pass():
    for spec_function in (make_exit_spec(exit_ok), make_wait_spec(wait_ok)):
        for seed in range(5):
            assert explore(spec_function, seed=seed, count=200).status == "tested"


# ---------- run_spec in a child process ----------

def test_statuses(tmp_path):
    assert one(tmp_path, '@spec("a", id="A-1")\ndef a(n: int):\n    assert n == n or n != n\n').status == "tested"
    assert one(tmp_path, '@spec("a", id="A-1")\ndef a(n: int):\n    ...\n').status == "unwritten"
    assert one(tmp_path, '@spec("a", id="A-1")\ndef a(n: int):\n    """later"""\n').status == "unwritten"
    r = one(tmp_path, '@spec("a", id="A-1")\ndef a(n: int):\n    assert n < 1000\n', seed=5)
    assert (r.status, r.arguments, r.choices, r.seed, r.id) == ("violated", {"n": "1000"}, [1000, 0], 5, "A-1")
    assert "AssertionError" in r.error and "one_spec.py:4" in r.error


def test_a_type_problem_is_an_error_that_names_the_parameter(tmp_path):
    r = one(tmp_path, '@spec("a", id="A-1")\ndef a(n: int, xs):\n    assert True\n')
    assert r.status == "error" and "parameter 'xs'" in r.detail and "has no type" in r.detail


def test_trap_1_a_contradictory_assume_is_no_value_and_says_how_many_were_tried(tmp_path):
    r = one(tmp_path, '@spec("t", id="TRAP-1")\ndef t(n: int):\n    assume(n > 3 and n < 2)\n    assert n == 1000\n')
    assert r.status == "no-value" and r.tries >= 200 and str(r.tries) in r.detail


def test_trap_2_an_endless_loop_is_a_timeout_with_its_value(tmp_path):
    r = one(tmp_path, '@spec("t", id="TRAP-2")\ndef t(n: int):\n    while n == n:\n        pass\n    assert False\n',
            timeout=0.5)
    assert r.status == "timeout" and r.arguments == {"n": "0"} and r.choices == [0, 0]


def test_a_second_timeout_is_found_among_values_not_the_first(tmp_path):
    r = one(tmp_path, '@spec("t", id="T-1")\ndef t(n: int):\n    while n == 2**63:\n        pass\n', timeout=0.5)
    assert r.status == "timeout" and r.arguments == {"n": str(2**63)}


def test_sys_exit_in_the_body_is_a_violation(tmp_path):
    r = one(tmp_path, 'import sys\n@spec("t", id="T-1")\ndef t(n: int):\n    sys.exit(3)\n')
    assert r.status == "violated" and "SystemExit" in r.error and r.tries == 1


def test_a_spec_that_mutates_its_argument_reports_the_original(tmp_path):
    r = one(tmp_path, '@spec("t", id="T-1")\ndef t(xs: list[int]):\n    n = len(xs)\n    xs.clear()\n    assert n < 2\n')
    assert r.status == "violated" and r.arguments == {"xs": "[0, 0]"}


def test_replay_runs_exactly_the_example(tmp_path):
    body = '@spec("a", id="A-1")\ndef a(xs: list[int]):\n    assert xs == sorted(xs)\n'
    (s,) = collect([write(tmp_path, "one_spec.py", body)])
    first = run_spec(s, seed=3)
    again = run_spec(s, seed=77, replay=first.choices)
    assert again.status == "violated" and again.arguments == first.arguments == {"xs": "[1, 0]"}
    assert run_spec(s, replay=[0]).status == "tested"


def test_same_seed_same_result(tmp_path):
    body = '@spec("a", id="A-1")\ndef a(s: str, n: int):\n    assert len(s) < 3 or n < 5\n'
    (s,) = collect([write(tmp_path, "one_spec.py", body)])
    a, b = run_spec(s, seed=9), run_spec(s, seed=9)
    assert a == b and a.status == "violated"


def test_same_result_across_hash_randomisation(tmp_path):
    path = write(tmp_path, "one_spec.py", '@spec("a", id="A-1")\ndef a(d: dict[str, int], s: str | None):\n'
                                          '    assert len(d) < 2 or s is None\n')
    code = "import sys\nfrom typedpython.spec import collect, run_spec\n(s,) = collect([sys.argv[1]])\n" \
           "r = run_spec(s, seed=4)\nprint(r.tries, r.arguments, r.choices, r.error)\n"
    outs = [subprocess.run([sys.executable, "-B", "-c", code, str(path)], capture_output=True, text=True, check=True,
                           env={**ENV, "PYTHONHASHSEED": h}).stdout for h in ("1", "987")]
    assert outs[0] == outs[1] and "violated" not in outs[0] and "{'d'" in outs[0]


@pytest.mark.parametrize("flags,env", [(["-O"], {}), (["-OO"], {}), ([], {"PYTHONOPTIMIZE": "1"})])
def test_assert_works_when_the_parent_runs_with_optimisation(tmp_path, flags, env):
    path = write(tmp_path, "one_spec.py", 'def helper(n):\n    assert n < 1000\n\n@spec("a", id="A-1")\n'
                                          'def a(n: int):\n    helper(n)\n')
    code = "import sys\nfrom typedpython.spec import collect, run_spec\n(s,) = collect([sys.argv[1]])\n" \
           "r = run_spec(s, seed=1)\nprint(sys.flags.optimize, r.status, r.arguments)\n"
    out = subprocess.run([sys.executable, "-B", *flags, "-c", code, str(path)], capture_output=True, text=True,
                         env={**ENV, **env}, check=True).stdout.split()
    assert out[0] != "0" and out[1:] == ["violated", "{'n':", "'1000'}"]


# ---------- collect ----------

def test_collect_files_and_directories(tmp_path):
    write(tmp_path, "spec_a.py", '@spec("a", id="A-1")\ndef a(n: int): ...\n')
    write(tmp_path, "b_spec.py", '@spec("b", id="B-1", why="#1")\ndef b(n: int): ...\n\n@spec("c", id="B-2")\n'
                                 'def c(n: int):\n    assert True\n')
    write(tmp_path, "other.py", '@spec("o", id="O-1")\ndef o(n: int): ...\n')
    (tmp_path / "sub").mkdir()
    write(tmp_path / "sub", "spec_d.py", '@spec("d", id="D-1")\ndef d(n: int): ...\n')
    found = collect([tmp_path])
    assert sorted(s.id for s in found) == ["A-1", "B-1", "B-2", "D-1"]  # other.py is not named like a spec file
    assert [s.id for s in collect([tmp_path / "other.py"])] == ["O-1"]  # but a named file is collected
    b = next(s for s in found if s.id == "B-1")
    assert (b.sentence, b.why, b.unwritten, b.line, b.function.__name__) == ("b", "#1", True, 2, "b")
    assert next(s for s in found if s.id == "B-2").unwritten is False


def test_a_decorated_function_is_still_callable_and_carries_its_spec(tmp_path):
    (s,) = collect([write(tmp_path, "one_spec.py", '@spec("a", id="A-1")\ndef a(n: int):\n    return n + 1\n')])
    assert s.function(1) == 2 and s.function.__typedpython_spec__ is s
    with pytest.raises(dataclasses.FrozenInstanceError):
        s.id = "X"


def test_collect_errors_for_two_equal_ids_and_for_none(tmp_path):
    a = write(tmp_path, "one_spec.py", '@spec("a", id="A-1")\ndef a(n: int): ...\n\n@spec("b", id="A-1")\n'
                                      'def b(n: int): ...\n')
    with pytest.raises(SpecError, match="A-1 is used twice"):
        collect([a])
    b = write(tmp_path, "two_spec.py", '@spec("a")\ndef a(n: int): ...\n')
    with pytest.raises(SpecError, match="has no id"):
        collect([b])


# ---------- the command line ----------

def cli(*args, cwd=None):
    return subprocess.run([sys.executable, "-B", "-m", "typedpython", "spec", *map(str, args)], capture_output=True,
                          text=True, env=ENV, cwd=cwd)


def test_command_line_exit_codes_and_output(tmp_path):
    write(tmp_path, "spec_ok.py", '@spec("fine", id="OK-1")\ndef ok(n: int):\n    assert n == n or n != n\n\n'
                                  '@spec("later", id="OK-2")\ndef later(n: int): ...\n')
    r = cli(tmp_path, "--seed", "1")
    assert r.returncode == 0 and "tested only" in r.stdout and "not written" in r.stdout and "seed" in r.stdout
    write(tmp_path, "spec_bad.py", '@spec("small", id="BAD-1")\ndef bad(n: int):\n    assert n < 1000\n\n'
                                   '@spec("vacuous", id="BAD-2")\ndef vacuous(n: int):\n    assume(n > 3 and n < 2)\n')
    r = cli(tmp_path, "--seed", "1")
    assert r.returncode == 1 and "VIOLATED" in r.stdout and "n = 1000" in r.stdout
    assert "no value meets the assumptions" in r.stdout and "replay: typedpython spec" in r.stdout
    only = cli(tmp_path, "OK-1")
    assert only.returncode == 0 and "BAD-1" not in only.stdout
    assert cli(tmp_path, "NOPE-1").returncode == 2
    assert cli(tmp_path, "--value", "1").returncode == 2  # needs one id
    assert cli(tmp_path / "nothing_here", "--bogus").returncode == 2


def test_the_replay_command_printed_for_a_violation_replays_it(tmp_path):
    path = write(tmp_path, "spec_bad.py", '@spec("s", id="BAD-1")\ndef bad(xs: list[int]):\n    assert xs == sorted(xs)\n')
    r = cli(path, "--seed", "2")
    line = next(l for l in r.stdout.splitlines() if "replay:" in l)
    value = line.rsplit("--value ", 1)[1]
    again = cli(path, "BAD-1", "--value", value)
    assert again.returncode == 1 and "xs = [1, 0]" in again.stdout
    assert cli(path, "BAD-1", "--value", "0").returncode == 0


def test_command_line_reports_a_timeout(tmp_path):
    path = write(tmp_path, "spec_slow.py", '@spec("s", id="SLOW-1")\ndef slow(n: int):\n    while True:\n        pass\n')
    r = cli(path, "--timeout", "0.5")
    assert r.returncode == 1 and "timeout" in r.stdout and "n = 0" in r.stdout
