"""Narrow versions of the AOT mode (#443, design typedpython-aot.md 5.1 (2); `aot/narrow.py`).

A function with a TAGGED int parameter gets a second version whose int parameters are int64 values inside
[-2**30, 2**30]; a call enters it after testing its arguments, or without a test where they are proved inside.

Every program here is run and compared with CPython (stdout, exit status) on arguments at both sides of the bound
and far beyond it, with values chosen so that entering the narrow version wrongly gives a wrong number (a wrapped
int64) and not a crash. The generated C is read for which version exists and how it is entered.
"""
from __future__ import annotations

import re

from test_aot_param_intervals import body, build_and_compare

B = 2 ** 30
EDGES = [["0"], ["7"], ["-7"], [str(B - 1)], [str(B)], [str(B + 1)], [str(-B)], [str(-B - 1)],
         [str(2 ** 62)], [str(-2 ** 62)], [str(2 ** 63 - 1)], [str(2 ** 63)], [str(-2 ** 63)], [str(-2 ** 63 - 1)],
         ["123456789012345678901234567890"], ["-123456789012345678901234567890"]]


def has(c_text: str, name: str) -> bool:
    return re.search(rf"^static int tpf_{re.escape(name)}\(", c_text, re.M) is not None


def test_a_value_from_the_command_line_enters_the_narrow_version_when_it_fits(tmp_path):
    """`cube(x)`: in the narrow version `x * x` is proved (at most 2**60) and the second multiplication is not (up to
    2**90), so that one is big-integer arithmetic there as well: exact at every edge."""
    c = build_and_compare(tmp_path, """
        import sys

        def cube(x: int) -> int:
            return x * x * x

        if __name__ == "__main__":
            print(cube(int(sys.argv[1])))
    """, EDGES)
    assert has(c, "cube") and has(c, "cube__narrow")
    assert "int64_t v_x" in body(c, "cube__narrow") and "tpa_int v_x" in body(c, "cube")
    assert "tpa_pmul_i64" in body(c, "cube__narrow")
    assert "tpa_int_is_narrow(" in c


def test_two_parameters_are_both_tested(tmp_path):
    """One argument inside and one outside must take the function as it was: `a * b` with a = 2**30, b = 2**40 fits,
    a = 2**30, b = 2**62 does not."""
    cases = [[a, b] for a in ("3", str(B), str(-B), str(B + 1)) for b in ("5", str(B), str(2 ** 40), str(2 ** 62),
                                                                          str(-2 ** 63), "9" * 25)]
    c = build_and_compare(tmp_path, """
        import sys

        def mul(a: int, b: int) -> int:
            return a * b + a - b

        if __name__ == "__main__":
            print(mul(int(sys.argv[1]), int(sys.argv[2])))
    """, cases)
    assert has(c, "mul__narrow")
    assert c.count("tpa_int_is_narrow(") >= 2


def test_a_raw_argument_beside_a_tagged_one_is_tested_too(tmp_path):
    """`k` is an int64 at the call (any int64: it is 3 * 10**18 here), `n` comes from the command line. The narrow
    version assumes both inside the bound, so the call tests `k` as well."""
    c = build_and_compare(tmp_path, """
        import sys

        def f(n: int, k: int) -> int:
            return n + k * 3

        def g(n: int, big: bool) -> int:
            k: int = 5
            if big:
                k = 3000000000000000000
            return f(n, k)

        if __name__ == "__main__":
            print(g(int(sys.argv[1]), False))
            print(g(int(sys.argv[1]), True))
    """, [["1"], [str(B)], [str(2 ** 63)]])
    assert has(c, "f__narrow")


def test_a_loop_bound_from_the_command_line_runs_on_machine_integers(tmp_path):
    c = build_and_compare(tmp_path, """
        import sys

        def tri(n: int) -> int:
            s: int = 0
            for i in range(n):
                s = s + i * i % 7
            return s

        if __name__ == "__main__":
            print(tri(int(sys.argv[1])))
    """, [["0"], ["1"], ["1000"], ["-5"]])
    narrow = body(c, "tri__narrow")
    assert "tpa_int_mul" not in narrow and "tpa_pmul_i64" in narrow


def test_a_call_from_a_narrow_version_enters_the_next_one_without_a_test(tmp_path):
    """`outer__narrow` calls `inner(i, n)` with both proved inside the bound: the call is `inner__narrow`'s."""
    c = build_and_compare(tmp_path, """
        import sys

        def inner(i: int, n: int) -> int:
            return i * n + 1

        def outer(n: int) -> int:
            s: int = 0
            for i in range(n):
                s = s + inner(i, n) % 11
            return s

        if __name__ == "__main__":
            print(outer(int(sys.argv[1])))
    """, [["0"], ["3"], ["500"], ["-1"]])
    narrow = body(c, "outer__narrow")
    assert "tpf_inner__narrow(" in narrow and "tpf_inner(" not in narrow and "is_narrow" not in narrow


def test_an_exception_is_the_same_in_both_versions(tmp_path):
    build_and_compare(tmp_path, """
        import sys

        def div(a: int, b: int) -> int:
            return a // b + a % b

        if __name__ == "__main__":
            print(div(int(sys.argv[1]), int(sys.argv[2])))
    """, [["7", "2"], ["7", "0"], [str(2 ** 80), "0"], [str(2 ** 80), "3"], ["-7", str(B + 5)]])


def test_a_parameter_the_body_makes_big_has_no_narrow_version(tmp_path):
    """`x = x * x * x * x` is not proved for an x inside the bound, so the parameter is TAGGED in the copy too and the
    copy is dropped."""
    c = build_and_compare(tmp_path, """
        import sys

        def grow(x: int) -> int:
            x = x * x * x * x
            return x + 1

        if __name__ == "__main__":
            print(grow(int(sys.argv[1])))
    """, [["3"], [str(B)], [str(2 ** 63)]])
    assert not has(c, "grow__narrow")


def test_recursion_enters_the_narrow_version_again(tmp_path):
    build_and_compare(tmp_path, """
        import sys

        def fact(n: int) -> int:
            if n <= 1:
                return 1
            return n * fact(n - 1)

        if __name__ == "__main__":
            print(fact(int(sys.argv[1])))
    """, [["0"], ["5"], ["25"], ["40"]])


def test_float_and_none_results(tmp_path):
    c = build_and_compare(tmp_path, """
        import sys

        def ratio(i: int, j: int) -> float:
            return 1.0 / ((i + j) * (i + j + 1) // 2 + i + 1)

        def show(n: int) -> None:
            print(n * n)

        if __name__ == "__main__":
            a: int = int(sys.argv[1])
            print(ratio(a, a))
            show(a)
    """, [["0"], ["9"], [str(B)], [str(B + 1)], [str(2 ** 64)]])
    assert has(c, "ratio__narrow") and has(c, "show__narrow")


def test_no_tagged_parameter_no_second_version(tmp_path):
    c = build_and_compare(tmp_path, """
        def sq(x: int) -> int:
            return x * x

        if __name__ == "__main__":
            print(sq(12))
    """, [[]])
    assert "__narrow" not in c


def test_a_function_named_like_a_version_is_kept(tmp_path):
    """A program that already has `f__narrow` keeps it: `f` then has no narrow version, so there is one C function of
    that name, the program's."""
    c = build_and_compare(tmp_path, """
        import sys

        def f__narrow(x: int) -> int:
            return x - 1

        def f(x: int) -> int:
            return x * x + f__narrow(x)

        if __name__ == "__main__":
            print(f(int(sys.argv[1])))
    """, [["4"], [str(2 ** 40)]])
    assert len(re.findall(r"^static int tpf_f__narrow\([^;]*\)$", c, re.M)) == 1
    assert "__narrow__narrow" not in c and "is_narrow" not in c


def test_spectral_norm_shape(tmp_path, n="100"):
    c = build_and_compare(tmp_path, """
        import sys

        def eval_a(i: int, j: int) -> float:
            return 1.0 / ((i + j) * (i + j + 1) // 2 + i + 1)

        def mul_av(n: int, v: list[float], out: list[float]) -> None:
            for i in range(n):
                s: float = 0.0
                for j in range(n):
                    s += eval_a(i, j) * v[j]
                out[i] = s

        if __name__ == "__main__":
            n: int = int(sys.argv[1])
            u: list[float] = [1.0] * n
            w: list[float] = [0.0] * n
            mul_av(n, u, w)
            print(w[0], w[n - 1])
    """, [[n], ["1"]])
    narrow = body(c, "mul_av__narrow")
    assert "tpf_eval_a__narrow(" in narrow and "tpa_int" not in narrow
    assert "tpa_int" not in body(c, "eval_a__narrow")


# --- a tuple of scalars, and the fact a completed store gives about its index (fannkuch) -------------------------------

def test_a_function_that_returns_a_tuple_of_scalars_has_a_narrow_version(tmp_path):
    c = build_and_compare(tmp_path, """
        import sys

        def both(x: int) -> tuple[int, int]:
            return x * x, x * x * x * x

        if __name__ == "__main__":
            a, b = both(int(sys.argv[1]))
            print(a, b)
    """, EDGES)
    assert has(c, "both__narrow")
    narrow = body(c, "both__narrow")
    assert "int64_t *out0" in narrow and "tpa_int *out1" in narrow      # x**2 fits, x**4 does not


def test_a_completed_store_bounds_its_index(tmp_path):
    """`count[r - 1] = r` completed, so `r - 1` is an index of a list: `r -= 1` cannot leave 64 bits. The loop ends by
    an IndexError when `n` is 0 or negative, as in CPython."""
    c = build_and_compare(tmp_path, """
        import sys

        def fill(n: int) -> int:
            count: list[int] = [0] * n
            r: int = n
            while r != 1:
                count[r - 1] = r
                r -= 1
            s: int = 0
            for i in range(n):
                s = s + count[i]
            return s

        if __name__ == "__main__":
            print(fill(int(sys.argv[1])))
    """, [["1"], ["2"], ["9"], ["0"], ["-3"]])
    narrow = body(c, "fill__narrow")
    assert "int64_t v_r" in narrow and "tpa_psub_i64" in narrow


def test_the_fact_of_a_store_ends_where_the_store_may_not_have_completed(tmp_path):
    """In the handler the store may have raised, so nothing is known of `r` there: `r - 1` at -2**63 must be a big
    integer, not a wrapped one. And an assignment of `r` ends the fact."""
    c = build_and_compare(tmp_path, """
        def after_handler(r: int) -> int:
            a: list[int] = [0, 0, 0]
            try:
                a[r] = 1
            except IndexError:
                return r - 1
            return r + 1

        def after_assignment(r: int, big: int) -> int:
            a: list[int] = [0, 0, 0]
            a[r] = 1
            r = big
            return r - 1

        def in_one_branch(r: int, yes: bool) -> int:
            a: list[int] = [0, 0, 0]
            if yes:
                a[2] = r
                a[r] = 1
            return r - 1

        if __name__ == "__main__":
            print(after_handler(-9223372036854775807 - 1))
            print(after_handler(1))
            print(after_assignment(1, -9223372036854775807 - 1))
            print(in_one_branch(-9223372036854775807 - 1, False))
            print(in_one_branch(1, True))
    """, [[]])
    for name in ("after_handler", "after_assignment", "in_one_branch"):
        assert "tpa_int_sub" in body(c, name), name


def test_fannkuch_runs_its_loops_on_machine_integers(tmp_path):
    from pathlib import Path
    src = Path(__file__).resolve().parents[4] / "benchmarks" / "typedpython" / "py" / "fannkuch.py"
    c = build_and_compare(tmp_path, src.read_text(encoding="utf-8"), [["1"], ["5"], ["7"]])
    narrow = body(c, "fannkuch__narrow")
    assert "int64_t v_r" in narrow and "int64_t v_i" in narrow and "tpa_i64_list *v_perm1" in narrow
