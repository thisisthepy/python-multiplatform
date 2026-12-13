"""TypedPython AOT (#443): `x % d` with an int64 divisor is an int64, whatever `x` is.

The result of a modulo lies between zero and the divisor. Before this change `%` was RAW only when both operands
were, so `s = (s * 48271) % MOD` (the product is not proved) made `s`, and every name it flows into, a TAGGED int.
Design: docs/design/typedpython-aot.md 5.1, "Modulo by an int64 divisor".

Covers:
  - a 200-bit left operand by positive and negative constants, by 2**63 - 1 and its negative, by a variable; the
    product of two big values; `-(2**63) % -1`; a left operand just above the small-int range;
  - a zero divisor under a big left operand raises CPython's ZeroDivisionError;
  - the generated C: the state of a generator loop is an `int64_t` and the modulo is `tpa_int_mod_i64`.
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

from typedpython import aot
from typedpython.aot import cc as cc_mod


def _write(tmp_path: Path, src: str, name: str = "prog.py") -> Path:
    p = tmp_path / name
    p.write_text(textwrap.dedent(src).lstrip(), encoding="utf-8")
    return p


def _run_aot(exe: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if cc_mod.sanitizing() and sys.platform.startswith("linux"):
        env["ASAN_OPTIONS"] = env.get("ASAN_OPTIONS", "") + ":detect_leaks=1"
    return subprocess.run([str(exe), *args], capture_output=True, text=True, env=env)


VALUES = """
    import sys

    MOD: int = 2147483647


    def next_state(s: int) -> int:
        return (s * 48271) % MOD


    def spread(x: int, d: int) -> int:
        return (x * x * x) % d


    def main() -> None:
        n: int = int(sys.argv[1])
        s: int = 12345
        acc: int = 0
        for _ in range(n):
            s = next_state(s)
            acc += s % 1000
        big: int = (1 << 200) + n
        a: int = big % 97
        b: int = big % -97
        c: int = (-big) % 97
        d: int = (-big) % -97
        e: int = big % 9223372036854775807
        f: int = (-big) % -9223372036854775807
        g: int = (big * big) % (n + 1)
        h: int = spread(n + 4000000000, 1000003)
        i: int = spread(-(n + 4000000000), -1000003)
        j: int = (n * 9223372036854775807) % 4611686018427387904
        k: int = (-(1 << 63)) % -1
        m: int = ((1 << 64) - 1) % (1 << 62)
        print(s, acc, a, b, c, d, e, f, g, h, i, j, k, m)


    if __name__ == "__main__":
        main()
"""

ZERO = """
    import sys


    def main() -> None:
        n: int = int(sys.argv[1])
        big: int = (1 << 200) + n
        z: int = n - n
        print("before")
        print(big % z)


    if __name__ == "__main__":
        main()
"""


def test_values_print_what_cpython_prints(tmp_path: Path) -> None:
    p = _write(tmp_path, VALUES)
    exe = aot.build(p, tmp_path / "prog_bin")
    seen: dict[str, str] = {}
    for arg in ("1000", "0", "77"):
        cp = subprocess.run([sys.executable, str(p), arg], capture_output=True, text=True)
        r = _run_aot(exe, [arg])
        assert cp.returncode == 0, cp.stderr
        assert (r.returncode, r.stdout, r.stderr) == (0, cp.stdout, ""), r.stderr
        seen[arg] = r.stdout
    assert seen["1000"].split()[2:6] == ["92", "-5", "5", "-92"]


def test_zero_divisor_raises_as_cpython(tmp_path: Path) -> None:
    p = _write(tmp_path, ZERO)
    exe = aot.build(p, tmp_path / "prog_bin")
    cp = subprocess.run([sys.executable, str(p), "5"], capture_output=True, text=True)
    r = _run_aot(exe, ["5"])
    assert cp.returncode == 1 and r.returncode == 1
    assert r.stdout == cp.stdout == "before\n"
    assert r.stderr.strip().splitlines()[-1] == cp.stderr.strip().splitlines()[-1]
    assert r.stderr.strip().splitlines()[-1].startswith("ZeroDivisionError")


def test_the_state_of_a_generator_loop_is_an_int64(tmp_path: Path) -> None:
    c_source = aot.generate(_write(tmp_path, VALUES))
    assert "static int tpf_next_state(int64_t v_s TPA_UNUSED, int64_t *out)" in c_source
    assert "int64_t v_s TPA_UNUSED = 0;" in c_source
    assert "tpa_int_mod_i64(" in c_source
