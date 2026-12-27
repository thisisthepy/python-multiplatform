"""Narrow versions in programs with threads, and for ints that are not parameters (#443 item 6; `aot/narrow.py`,
`aot/outline.py`, design typedpython-aot.md 5.1).

Every program is run and compared with CPython on both sides of the bound 2**30 and beyond 64 bits. The generated C is
read for which versions exist. The values are chosen so that a narrow version entered wrongly prints a wrong number.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import textwrap

from test_aot_narrow_versions import B, EDGES, has
from test_aot_param_intervals import body, build_and_compare


def loops(c: str) -> list[str]:
    return sorted(set(re.findall(r"^static int tpf_(\w+__loop\d+(?:__narrow)?)\(", c, re.M)))


WORK = """
    import sys
    import threading


    class Part:
        lo: int
        hi: int
        n: int
        total: int

        def __init__(self, lo: int, hi: int, n: int) -> None:
            self.lo = lo
            self.hi = hi
            self.n = n
            self.total = 0


    def work(p: Part) -> None:
        t = 0
        n = p.n
        for i in range(p.lo, p.hi):
            for j in range(n, n + 3):
                t += (i + j) * (i + j + 1) * j
        p.total = t


    def main() -> None:
        base = int(sys.argv[1])
        parts: list[Part] = []
        threads: list[threading.Thread] = []
        for k in range(4):
            p = Part(base + 50 * k, base + 50 * (k + 1), base - k)
            parts.append(p)
            threads.append(threading.Thread(target=work, args=(p,)))
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        for p in parts:
            print(p.total)


    if __name__ == "__main__":
        main()
"""


def test_a_loop_over_ints_from_fields_is_narrow_in_every_thread(tmp_path):
    """`(i + j) * (i + j + 1) * j` passes 2**63 inside the narrow version (arguments up to 2**30), in four threads at once;
    beyond the bound the threads take the loop as it was, and near it some take one and some the other."""
    c = build_and_compare(tmp_path, WORK, [*EDGES, [str(B - 25)], [str(B - 75)], [str(-B + 1)], [str(2 ** 21)]])
    assert loops(c) == ["work__loop1", "work__loop1__narrow"]
    assert "int64_t v_n" in body(c, "work__loop1__narrow") and "tpa_int v_n" in body(c, "work__loop1")


def test_a_field_another_thread_rewrites_is_read_once(tmp_path):
    """One thread writes `n` between 1000 and 10**30 while others loop over the value they read. A sum belongs to one of
    the two values: a loop that tested one and used the other would print neither."""
    build_and_compare(tmp_path, """
        import sys
        import threading


        class Box:
            n: int
            bad: int

            def __init__(self, n: int) -> None:
                self.n = n
                self.bad = 0


        def total(n: int) -> int:
            t = 0
            for i in range(40):
                t += (n + i) * n
            return t


        def writer(b: Box, small: int, big: int) -> None:
            for k in range(20000):
                b.n = big
                b.n = small


        def reader(b: Box, seen: Box, small: int, big: int) -> None:
            for k in range(20000):
                n = b.n
                t = 0
                for i in range(40):
                    t += (n + i) * n
                if t != total(small) and t != total(big):
                    seen.bad = seen.bad + 1


        def main() -> None:
            small = int(sys.argv[1])
            big = int(sys.argv[2])
            b = Box(small)
            seen: list[Box] = []
            threads: list[threading.Thread] = [threading.Thread(target=writer, args=(b, small, big))]
            for k in range(3):
                s = Box(0)
                seen.append(s)
                threads.append(threading.Thread(target=reader, args=(b, s, small, big)))
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            for s in seen:
                print(s.bad)


        if __name__ == "__main__":
            main()
    """, [["1000", str(10 ** 30)], ["7", str(B + 1)]])


def appends(c: str, name: str) -> set[str]:
    """What appends in a function; `tpa_s_...` takes the list's lock."""
    return set(re.findall(r"tpa_\w*append\w*", body(c, name)))


def test_a_shared_list_keeps_its_lock_in_a_narrow_version(tmp_path):
    """The thread-escape analysis answers for `fill__narrow` as for `fill`: no append is lost."""
    c = build_and_compare(tmp_path, """
        import sys
        import threading


        def fill(out: list[float], n: int, k: int) -> None:
            for j in range(n):
                out.append(float(j * k))


        def main() -> None:
            n = int(sys.argv[1])
            out: list[float] = []
            threads: list[threading.Thread] = []
            for k in range(4):
                threads.append(threading.Thread(target=fill, args=(out, n, k)))
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            print(len(out))
            total = 0.0
            for x in out:
                total += x
            print(total)


        if __name__ == "__main__":
            main()
    """, [["20000"]])
    assert has(c, "fill__narrow")
    assert appends(c, "fill") == appends(c, "fill__narrow") == {"tpa_s_f64_append"}


def test_a_list_no_thread_shares_takes_no_lock_in_a_narrow_version(tmp_path):
    c = build_and_compare(tmp_path, """
        import sys
        import threading


        def fill(n: int) -> int:
            out: list[float] = []
            for j in range(n):
                out.append(float(j))
            return len(out)


        def work(n: int) -> None:
            print(fill(n))


        def main() -> None:
            t = threading.Thread(target=work, args=(int(sys.argv[1]),))
            t.start()
            t.join()


        if __name__ == "__main__":
            main()
    """, [["1000"]])
    assert appends(c, "fill") == appends(c, "fill__narrow") == {"tpa_f64_append"}


def test_a_loop_of_main_over_an_argument_is_narrow(tmp_path):
    """Without threads: `n` is a local of `main`, never a parameter. Several names leave the loop."""
    c = build_and_compare(tmp_path, """
        import sys


        def main() -> None:
            n = int(sys.argv[1])
            a = 1
            b = 0
            x = 0.5
            for i in range(n - 5, n + 5):
                if i % 3 == 0:
                    continue
                if b > 10 ** 25:
                    break
                a = a * 3 + i * i * i
                b += a * n
                x += float(i) / 3.0
            print(a, b, x)


        if __name__ == "__main__":
            main()
    """, EDGES)
    assert loops(c) == ["main__loop1", "main__loop1__narrow"]


def test_what_a_loop_leaves_behind(tmp_path):
    """The loop variable after the loop, a loop that runs no iteration, one in another loop, a `while`."""
    build_and_compare(tmp_path, """
        import sys


        def main() -> None:
            n = int(sys.argv[1])
            m = int(sys.argv[2])
            i = -1
            t = 0
            for r in range(3):
                for i in range(n, m):
                    t += i * n
                print(i, t, r)
                k = 0
                while k * k < m and k < 1000:
                    k += 1
                    t -= k * n
                print(k, t)


        if __name__ == "__main__":
            main()
    """, [["0", "0"], ["5", "3"], ["3", "9"], [str(B - 2), str(B + 3)], [str(2 ** 62), str(2 ** 62 + 4)],
          [str(-2 ** 63 - 2), str(-2 ** 63 + 2)]])


def test_the_bounds_are_evaluated_once_and_in_order(tmp_path):
    build_and_compare(tmp_path, """
        import sys


        def show(x: int) -> int:
            print("bound", x)
            return x


        def main() -> None:
            n = int(sys.argv[1])
            t = 0
            for i in range(show(n), show(n + 4)):
                n = n * 2 - i
                t += n
            print(t, n)


        if __name__ == "__main__":
            main()
    """, EDGES)


def test_an_exception_in_a_loop(tmp_path):
    """Caught by the caller; and a loop inside a `try` stays, because the handler reads what it had assigned."""
    c = build_and_compare(tmp_path, """
        import sys


        def run(n: int) -> int:
            m = n + int("0")
            t = 0
            for i in range(5):
                t += m // (3 - i)
            return t


        def main() -> None:
            n = int(sys.argv[1])
            try:
                print(run(n))
            except ZeroDivisionError as e:
                print("caught", e)
            t = 0
            try:
                for i in range(5):
                    t += n // (3 - i)
            except ZeroDivisionError:
                print("kept", t)


        if __name__ == "__main__":
            main()
    """, EDGES)
    assert not [n for n in loops(c) if n.startswith("main")]


def test_a_loop_that_reads_a_field_stays(tmp_path):
    c = build_and_compare(tmp_path, """
        import sys


        class Box:
            n: int

            def __init__(self, n: int) -> None:
                self.n = n


        def work(b: Box) -> int:
            t = 0
            for i in range(10):
                t += b.n * i
            return t


        def main() -> None:
            print(work(Box(int(sys.argv[1]))))


        if __name__ == "__main__":
            main()
    """, EDGES)
    assert loops(c) == []


def test_the_generated_c_does_not_depend_on_the_hash_seed(tmp_path):
    src = tmp_path / "prog.py"
    src.write_text(textwrap.dedent(WORK).lstrip(), encoding="utf-8")
    code = "import sys; from pathlib import Path; from typedpython import aot; print(aot.generate(Path(sys.argv[1])))"
    texts = set()
    for seed in ("1", "2", "3", "4"):
        env = {**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": os.pathsep.join(sys.path)}
        r = subprocess.run([sys.executable, "-c", code, str(src)], capture_output=True, text=True, env=env)
        assert r.returncode == 0, r.stderr
        texts.add(r.stdout)
    assert len(texts) == 1
