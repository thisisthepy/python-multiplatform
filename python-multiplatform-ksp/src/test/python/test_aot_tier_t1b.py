"""TypedPython AOT, tier T step 1b (PR-T1b, #443): objects shared between threads, and `with lock:`
(docs/design/typedpython-aot.md 4.4.1 "T1b as built"; agent proposal, not owner-confirmed).

Every program is differential and interleaving-independent: built with the AOT mode and run beside the reference CPython
(`threaded_diff` of the T1a tests). A program whose outcome depends on the interleaving (an unlocked read-modify-write)
is checked by `outcome_set`: the AOT result must satisfy a hand-written predicate, and the same predicate is first checked
against CPython samples, so it cannot be stricter than CPython. The thread-escape analysis (`aot/escape.py`) is tested
through `aot.explain_shared`, which prints why a site is shared (the roots R1 to R4 of 4.4.1), with one positive and one
negative program per root.

Red before T1b: every program here that hands a list or an instance to a thread was `aot/thread-share`, `with lock:` was
`aot/statement`, and a module slot was `aot/global`.
"""
from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from test_aot_tier_s1 import _env, _need_cc, _write
from test_aot_tier_t1a import HEAD, MAIN, refused, threaded_diff
from typedpython import aot


def outcome_set(tmp_path: Path, source: str, predicate, *, runs: int = 6, name: str = "prog.py") -> None:
    """Run the AOT build `runs` times and CPython a few times: the last stdout line of every run is an int that must satisfy
    `predicate`. The predicate is hand-written from the model of the program, and CPython's own results are checked first."""
    _need_cc()
    src = _write(tmp_path, HEAD + textwrap.dedent(source).lstrip() + MAIN, name)
    for _ in range(3):
        py = subprocess.run([sys.executable, "-W", "ignore::SyntaxWarning", str(src)], capture_output=True, timeout=60)
        assert py.returncode == 0, py.stderr[-1500:]
        assert predicate(int(py.stdout.split()[-1])), ("the predicate is stricter than CPython", py.stdout)
    exe = aot.build(src, tmp_path / (src.stem + "_bin"))
    for _ in range(runs):
        nat = subprocess.run([str(exe)], capture_output=True, env=_env(), timeout=60)
        assert nat.returncode == 0, nat.stderr[-1500:]
        assert predicate(int(nat.stdout.split()[-1])), nat.stdout


def lists_of(text: str) -> str:
    """The report lines of list and instance sites (the Thread handles are always shared, R3)."""
    return "\n".join(x for x in text.splitlines() if "Thread" not in x)


def shared_report(tmp_path: Path, source: str) -> str:
    src = _write(tmp_path, HEAD + textwrap.dedent(source).lstrip() + MAIN)
    return aot.explain_shared(src)


# --- R1: an argument of a Thread ------------------------------------------------------------------------------------

def test_r1_disjoint_slots_of_a_shared_list(tmp_path: Path):
    threaded_diff(tmp_path, """
        def fill(res: list[int], i: int) -> None:
            res[i] = i * i + 1


        def main() -> None:
            res: list[int] = [0] * 4
            ts: list[threading.Thread] = []
            for i in range(4):
                t = threading.Thread(target=fill, args=(res, i))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            print(res)
    """, status=0)


def test_r1_float_and_bool_lists(tmp_path: Path):
    threaded_diff(tmp_path, """
        def fill(xs: list[float], flags: list[bool], i: int) -> None:
            xs[i] = i * 0.5
            flags[i] = i % 2 == 0


        def main() -> None:
            xs: list[float] = [0.0] * 3
            flags: list[bool] = [False] * 3
            ts: list[threading.Thread] = []
            for i in range(3):
                t = threading.Thread(target=fill, args=(xs, flags, i))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            print(xs, flags)
    """, status=0)


def test_locked_counter_in_a_list_with_statement(tmp_path: Path):
    threaded_diff(tmp_path, """
        def work(c: list[int], lock: threading.Lock, n: int) -> None:
            for _ in range(n):
                with lock:
                    c[0] = c[0] + 1


        def main() -> None:
            c: list[int] = [0]
            lock = threading.Lock()
            ts: list[threading.Thread] = []
            for i in range(4):
                t = threading.Thread(target=work, args=(c, lock, 2000))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            print(c[0])
    """, status=0)


def test_locked_counter_with_acquire_release(tmp_path: Path):
    threaded_diff(tmp_path, """
        def work(c: list[int], lock: threading.Lock, n: int) -> None:
            for _ in range(n):
                lock.acquire()
                c[0] += 1
                lock.release()


        def main() -> None:
            c: list[int] = [0]
            lock = threading.Lock()
            ts: list[threading.Thread] = []
            for i in range(3):
                t = threading.Thread(target=work, args=(c, lock, 1500))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            print(c[0])
    """, status=0)


def test_append_from_many_threads(tmp_path: Path):
    """`append` is atomic on a container (a per-list lock): no element is lost, the final length is exact."""
    threaded_diff(tmp_path, """
        def work(out: list[int], k: int) -> None:
            for j in range(500):
                out.append(k * 1000 + j)


        def main() -> None:
            out: list[int] = []
            ts: list[threading.Thread] = []
            for k in range(4):
                t = threading.Thread(target=work, args=(out, k))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            total = 0
            for v in out:
                total += v
            print(len(out), total)
    """, status=0)


def test_append_str_from_threads(tmp_path: Path):
    threaded_diff(tmp_path, """
        def work(out: list[str], k: int) -> None:
            for j in range(200):
                out.append("w" + str(k))


        def main() -> None:
            out: list[str] = []
            ts: list[threading.Thread] = []
            for k in range(3):
                t = threading.Thread(target=work, args=(out, k))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            print(len(out), out.count("w0"), out.count("w1"), out.count("w2"))
    """, status=0)


def test_big_int_list_shared(tmp_path: Path):
    threaded_diff(tmp_path, """
        def work(xs: list[int], i: int) -> None:
            xs[i] = 2 ** (70 + i)


        def main() -> None:
            xs: list[int] = [0] * 3
            ts: list[threading.Thread] = []
            for i in range(3):
                t = threading.Thread(target=work, args=(xs, i))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            print(xs)
    """, status=0)


def test_shared_instance_counters_under_a_lock(tmp_path: Path):
    threaded_diff(tmp_path, """
        class Stats:
            hits: int
            total: float

            def __init__(self) -> None:
                self.hits = 0
                self.total = 0.0


        def work(s: Stats, lock: threading.Lock, n: int) -> None:
            for i in range(n):
                with lock:
                    s.hits = s.hits + 1
                    s.total = s.total + 0.5


        def main() -> None:
            s = Stats()
            lock = threading.Lock()
            ts: list[threading.Thread] = []
            for _ in range(4):
                t = threading.Thread(target=work, args=(s, lock, 1000))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            print(s.hits, s.total)
    """, status=0)


def test_shared_instance_str_and_list_fields(tmp_path: Path):
    """R4: a reference field of a shared instance is replaced and read under the class's spin lock (no use after free)."""
    threaded_diff(tmp_path, """
        class Box:
            label: str
            items: list[int]

            def __init__(self) -> None:
                self.label = "start"
                row: list[int] = [0]
                self.items = row


        def churn(b: Box, k: int) -> None:
            for i in range(300):
                b.label = "w" + str(k) + "-" + str(i)
                row: list[int] = [k, i]
                b.items = row
                xs = b.items
                n = len(b.label) + len(xs)
                if n < 0:
                    print("never")


        def main() -> None:
            b = Box()
            ts: list[threading.Thread] = []
            for k in range(3):
                t = threading.Thread(target=churn, args=(b, k))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            ys = b.items
            print(len(ys), b.label.startswith("w"))
    """, status=0)


def test_r4_container_inside_a_shared_instance(tmp_path: Path):
    threaded_diff(tmp_path, """
        class Hub:
            log: list[int]

            def __init__(self, log: list[int]) -> None:
                self.log = log


        def work(h: Hub, k: int) -> None:
            log = h.log
            for j in range(100):
                log.append(k)


        def main() -> None:
            log: list[int] = []
            h = Hub(log)
            ts: list[threading.Thread] = []
            for k in range(3):
                t = threading.Thread(target=work, args=(h, k))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            total = 0
            for v in log:
                total += v
            print(len(log), total)
    """, status=0)


def test_module_slots(tmp_path: Path):
    threaded_diff(tmp_path, """
        counts: list[int] = [0, 0]
        guard = threading.Lock()


        def bump(i: int) -> None:
            for _ in range(500):
                with guard:
                    counts[i % 2] += 1


        def main() -> None:
            ts: list[threading.Thread] = []
            for i in range(4):
                t = threading.Thread(target=bump, args=(i,))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            print(counts)
    """, status=0)


def test_module_slot_read_by_helper_functions(tmp_path: Path):
    threaded_diff(tmp_path, """
        table: list[int] = [3, 1, 4, 1, 5]


        def look(i: int) -> int:
            return table[i]


        def work(i: int) -> None:
            print("w", look(i))


        def main() -> None:
            print(look(2))
            t = threading.Thread(target=work, args=(1,))
            t.start()
            t.join()
    """, status=0)


# --- outcome sets: the interleaving decides, the model bounds it -------------------------------------------------------

def test_unlocked_read_modify_write_has_a_bounded_outcome(tmp_path: Path):
    """`c[0] = c[0] + 1` is two operations: updates can be lost (CPython loses them too), but never invented or torn (the model's bounds: at least 2, at most 4 * 1000)."""
    outcome_set(tmp_path, """
        def work(c: list[int]) -> None:
            for _ in range(1000):
                c[0] = c[0] + 1


        def main() -> None:
            c: list[int] = [0]
            ts: list[threading.Thread] = []
            for _ in range(4):
                t = threading.Thread(target=work, args=(c,))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            print(c[0])
    """, lambda v: 2 <= v <= 4000)


def test_a_reader_sees_only_values_written(tmp_path: Path):
    outcome_set(tmp_path, """
        def writer(c: list[int]) -> None:
            for i in range(2000):
                c[0] = (i % 2) * 7


        def reader(c: list[int], seen: list[int]) -> None:
            for _ in range(2000):
                v = c[0]
                if v != 0 and v != 7:
                    seen[0] = seen[0] + 1


        def main() -> None:
            c: list[int] = [0]
            seen: list[int] = [0]
            a = threading.Thread(target=writer, args=(c,))
            b = threading.Thread(target=reader, args=(c, seen))
            a.start()
            b.start()
            a.join()
            b.join()
            print(seen[0])
    """, lambda v: v == 0)


# --- with lock: ------------------------------------------------------------------------------------------------------

def test_with_lock_releases_on_return_break_continue_and_raise(tmp_path: Path):
    threaded_diff(tmp_path, """
        def early(lock: threading.Lock, n: int) -> int:
            with lock:
                if n > 2:
                    return n
            return 0


        def loop(lock: threading.Lock) -> int:
            total = 0
            for i in range(6):
                with lock:
                    if i == 1:
                        continue
                    if i == 4:
                        break
                    total += i
            return total


        def failing(lock: threading.Lock) -> None:
            with lock:
                raise ValueError("boom")


        def main() -> None:
            lock = threading.Lock()
            print(early(lock, 5), early(lock, 1), lock.locked())
            print(loop(lock), lock.locked())
            try:
                failing(lock)
            except ValueError as e:
                print("caught", e, lock.locked())
            print(lock.acquire(False))
            lock.release()
    """, status=0)


def test_with_lock_as_and_nested(tmp_path: Path):
    threaded_diff(tmp_path, """
        def main() -> None:
            a = threading.Lock()
            b = threading.Lock()
            with a as got:
                print(got, a.locked(), b.locked())
                with b:
                    print(a.locked(), b.locked())
            with a, b:
                print(a.locked(), b.locked())
            print(a.locked(), b.locked())
    """, status=0)


def test_with_lock_body_released_the_lock_itself(tmp_path: Path):
    threaded_diff(tmp_path, """
        def main() -> None:
            a = threading.Lock()
            try:
                with a:
                    a.release()
            except RuntimeError as e:
                print("RuntimeError", e)
            print(a.locked())
    """, status=0)


def test_with_lock_in_a_thread_with_a_field_lock(tmp_path: Path):
    threaded_diff(tmp_path, """
        class Acc:
            lock: threading.Lock
            n: int

            def __init__(self) -> None:
                self.lock = threading.Lock()
                self.n = 0

            def add(self, k: int) -> None:
                with self.lock:
                    self.n = self.n + k


        def work(a: Acc) -> None:
            for _ in range(800):
                a.add(1)


        def main() -> None:
            a = Acc()
            ts: list[threading.Thread] = []
            for _ in range(4):
                t = threading.Thread(target=work, args=(a,))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            print(a.n)
    """, status=0)


# --- the analysis: the roots R1 to R4, positive and negative ------------------------------------------------------------

def test_report_r1_names_the_argument(tmp_path: Path):
    text = shared_report(tmp_path, """
        def f(xs: list[int]) -> None:
            xs[0] = 1


        def main() -> None:
            shared: list[int] = [0, 0]
            t = threading.Thread(target=f, args=(shared,))
            t.start()
            t.join()
            print(shared[0])
    """)
    line = [x for x in text.splitlines() if "shared" in x and "list" in x][0]
    assert "heap-rc (shared)" in line and "R1" in line and "f" in line


def test_report_r1_fresh_transfer_is_not_shared(tmp_path: Path):
    text = shared_report(tmp_path, """
        def f(xs: list[int]) -> None:
            xs[0] = 1


        def main() -> None:
            t = threading.Thread(target=f, args=([0] * 3,))
            t.start()
            t.join()
    """)
    assert "heap-rc (shared)" not in lists_of(text) and "transfer" in text


def test_report_r2_module_slot_two_contexts_and_negative(tmp_path: Path):
    both = shared_report(tmp_path, """
        seen: list[int] = [0]


        def f() -> None:
            seen[0] = 1


        def main() -> None:
            t = threading.Thread(target=f)
            t.start()
            seen[0] = 2
            t.join()
    """)
    assert "R2" in both and "seen" in both
    only_main = shared_report(tmp_path, """
        seen: list[int] = [0]


        def f(k: int) -> None:
            print(k)


        def main() -> None:
            t = threading.Thread(target=f, args=(1,))
            t.start()
            t.join()
            seen[0] = 2
            print(seen[0])
    """)
    assert "seen" in only_main and "R2" not in only_main and "heap-rc (shared)" not in lists_of(only_main)


def test_report_r3_lock_and_thread_sites(tmp_path: Path):
    text = shared_report(tmp_path, """
        def f() -> None:
            pass


        def main() -> None:
            lock = threading.Lock()
            t = threading.Thread(target=f)
            t.start()
            t.join()
            lock.acquire()
            lock.release()
    """)
    assert text.count("R3") >= 2 and "Lock" in text and "Thread" in text


def test_report_r4_content_of_a_shared_object(tmp_path: Path):
    text = shared_report(tmp_path, """
        class Hub:
            log: list[int]

            def __init__(self, log: list[int]) -> None:
                self.log = log


        def f(h: Hub) -> None:
            h.log.append(1)


        def main() -> None:
            log: list[int] = []
            h = Hub(log)
            t = threading.Thread(target=f, args=(h,))
            t.start()
            t.join()
    """)
    assert "R4" in text and "log" in text
    local = shared_report(tmp_path, """
        class Hub:
            log: list[int]

            def __init__(self, log: list[int]) -> None:
                self.log = log


        def f(k: int) -> None:
            print(k)


        def main() -> None:
            log: list[int] = []
            h = Hub(log)
            h.log.append(1)
            t = threading.Thread(target=f, args=(1,))
            t.start()
            t.join()
    """)
    assert "R4" not in local and "heap-rc (shared)" not in lists_of(local)


def test_report_names_sharing_through_a_call_chain(tmp_path: Path):
    """Flow through parameters, returns and a store into another shared object (the closure, step 5)."""
    text = shared_report(tmp_path, """
        def make() -> list[int]:
            return [1, 2]


        def pass_on(xs: list[int]) -> list[int]:
            return xs


        def f(xs: list[int]) -> None:
            xs[0] = 5


        def main() -> None:
            a = make()
            b = pass_on(a)
            t = threading.Thread(target=f, args=(b,))
            t.start()
            t.join()
            print(a)
    """)
    assert "heap-rc (shared)" in text and "make" in text


def test_programs_without_threads_have_no_shared_report(tmp_path: Path):
    src = _write(tmp_path, "def main() -> None:\n    xs: list[int] = [1]\n    print(xs)\n" + MAIN)
    assert aot.explain_shared(src).strip() == "no threads"


# --- refusals --------------------------------------------------------------------------------------------------------

def test_shared_dict_and_set_are_t1c(tmp_path: Path):
    for typ, make in (("dict[str, int]", "{}"), ("set[int]", "{1}")):
        rules = refused(tmp_path, f"""
            def f(d: {typ}) -> None:
                pass


            def main() -> None:
                d: {typ} = {make}
                t = threading.Thread(target=f, args=(d,))
                t.start()
        """)
        assert "aot/thread-share" in rules, (typ, rules)


def test_shared_cyclic_class_is_refused(tmp_path: Path):
    assert "aot/thread-cycle" in refused(tmp_path, """
        class Node:
            val: int
            peer: "Node | None"

            def __init__(self, val: int) -> None:
                self.val = val
                self.peer = None


        def f(n: Node) -> None:
            pass


        def link(a: Node, b: Node) -> None:
            a.peer = b
            b.peer = a


        def main() -> None:
            n = Node(1)
            link(n, Node(2))
            t = threading.Thread(target=f, args=(n,))
            t.start()
    """)


def test_with_of_a_non_lock_is_refused(tmp_path: Path):
    rules = refused(tmp_path, """
        def main() -> None:
            x: list[int] = [1]
            with x:
                print(1)
    """)
    assert rules & {"aot/with", "aot/type", "aot/front-end", "aot/verify", "aot/statement"}


def test_module_slot_rebinding_is_refused(tmp_path: Path):
    assert "aot/global" in refused(tmp_path, """
        counts: list[int] = [0]


        def f() -> None:
            global counts
            counts = [1]


        def main() -> None:
            f()
    """)
    assert "aot/global" in refused(tmp_path, """
        counts: list[int] = [0]
        counts: list[int] = [1]


        def main() -> None:
            print(counts[0])
    """)


def test_start_in_a_module_body_is_refused(tmp_path: Path):
    src = _write(tmp_path, HEAD + "def f() -> None:\n    pass\n\n\nthreading.Thread(target=f).start()\n" + MAIN)
    with pytest.raises(aot.AotError) as raised:
        aot.generate(src)
    assert "aot/thread-start-site" in {f.rule for f in raised.value.findings}


def test_event_stays_refused(tmp_path: Path):
    assert "aot/thread-api" in refused(tmp_path, """
        def main() -> None:
            e = threading.Event()
            e.set()
    """)


# --- the mutant: an analysis that says nothing is shared must be caught -------------------------------------------------

def test_mutant_nothing_shared_is_caught(tmp_path: Path, monkeypatch):
    """With the analysis replaced by "nothing is shared" the container locks and the class lock are not taken and the
    appends of the many-threads test lose elements (or the sanitizer reports the race)."""
    _need_cc()
    from typedpython.aot import escape
    src = _write(tmp_path, HEAD + textwrap.dedent("""
        def work(out: list[int], k: int) -> None:
            for j in range(3000):
                out.append(j)


        def main() -> None:
            out: list[int] = []
            ts: list[threading.Thread] = []
            for k in range(4):
                t = threading.Thread(target=work, args=(out, k))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            print(len(out))
    """) + MAIN)
    good = aot.build(src, tmp_path / "good")
    monkeypatch.setattr(escape, "MUTANT_NOTHING_SHARED", True)
    bad = aot.build(src, tmp_path / "bad")
    ok = subprocess.run([str(good)], capture_output=True, env=_env(), timeout=60)
    assert ok.stdout.strip() == b"12000", ok.stderr[-800:]
    caught = False
    for _ in range(20):
        r = subprocess.run([str(bad)], capture_output=True, env=_env(), timeout=60)
        if r.returncode != 0 or r.stdout.strip() != b"12000":
            caught = True
            break
    assert caught, "the mutant (nothing shared) was not distinguished from the real build"
