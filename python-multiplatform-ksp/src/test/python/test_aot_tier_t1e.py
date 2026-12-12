"""TypedPython AOT, tier T step 1e (PR-T1e, #443): `threading.RLock`, `Condition`, `Semaphore`, `BoundedSemaphore` and
`Barrier` (docs/design/typedpython-aot.md 4.4.3; agent proposal, not owner-confirmed).

Every program is checked against the reference CPython (the free-threaded 3.15t): `threaded_diff` for a result no
interleaving changes, `outcome_lines` for a racy or timed program. NaN timeouts are judged against CPython 3.15.2 (the
release the CI runs): a CPython that lacks its check skips those tests, as T1d does.

Red before T1e: every one of the five was `aot/thread-api` (`threading.X` is outside the threads tier).
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from test_aot_tier_t1a import refused, threaded_diff
from test_aot_tier_t1c import outcome_lines
from test_aot_tier_t1d import _within

# 3.15.0rc1 spins on a NaN timeout of a Condition wait; 3.15.2 raises ValueError (T1d `test_nan_timeouts_raise_as_cpython_3_15_2`)
needs_nan_check = pytest.mark.skipif(sys.version_info < (3, 15, 1),
                                     reason="CPython before 3.15.2 does not reject a NaN timeout of a Condition wait")


# --- RLock ------------------------------------------------------------------------------------------------------------

def test_rlock_reentry_depth_and_release_errors(tmp_path: Path):
    threaded_diff(tmp_path, """
        def main() -> None:
            r = threading.RLock()
            try:
                r.release()
            except RuntimeError as e:
                print("RuntimeError", e)
            print(r.locked())
            print(r.acquire(), r.acquire(), r.acquire(False), r.locked())
            r.release()
            r.release()
            print(r.locked())
            r.release()
            print(r.locked())
            try:
                r.release()
            except RuntimeError as e:
                print("RuntimeError", e)
            with r:
                with r:
                    print("nested", r.locked())
            print(r.locked())
            with r as got:
                print(got)
    """, status=0)


def test_rlock_other_thread_cannot_release_or_take_it(tmp_path: Path):
    threaded_diff(tmp_path, """
        def other(r: threading.RLock) -> None:
            try:
                r.release()
            except RuntimeError as e:
                print("RuntimeError", e)
            print(r.acquire(False), r.acquire(timeout=0.01), r.acquire(True, 0), r.locked())


        def main() -> None:
            r = threading.RLock()
            r.acquire()
            r.acquire()
            t = threading.Thread(target=other, args=(r,))
            t.start()
            t.join()
            r.release()
            r.release()
            t = threading.Thread(target=other, args=(r,))
            t.start()
            t.join()
    """, status=0)


def test_rlock_acquire_timeout_forms(tmp_path: Path):
    """The conversions and errors are `Lock.acquire`'s (T1d), also for a held re-entry (which never waits)."""
    threaded_diff(tmp_path, """
        def acq(r: threading.RLock, b: bool, t: float) -> None:
            try:
                print(r.acquire(b, t))
                r.release()
            except ValueError as e:
                print("ValueError", e)
            except OverflowError as e:
                print("OverflowError", e)


        def hold(r: threading.RLock, done: threading.Event, go: threading.Event) -> None:
            r.acquire()
            done.set()
            go.wait()
            r.release()


        def main() -> None:
            r = threading.RLock()
            xs: list[float] = [-2.0, -1.0, 0.0, 0.01, 1e300, float("inf")]
            for x in xs:
                acq(r, True, x)
            for x in xs:
                acq(r, False, x)
            done = threading.Event()
            go = threading.Event()
            t = threading.Thread(target=hold, args=(r, done, go))
            t.start()
            done.wait()
            print(r.acquire(False), r.acquire(timeout=0.02), r.acquire(True, 0), r.locked())
            go.set()
            t.join()
            print(r.acquire(True, 5), r.locked())
    """, status=0)


def test_rlock_unreleased_in_uncaught_error_line(tmp_path: Path):
    threaded_diff(tmp_path, """
        def main() -> None:
            r = threading.RLock()
            print("before")
            r.release()
    """, status=1)


@needs_nan_check
def test_rlock_nan_timeout(tmp_path: Path):
    threaded_diff(tmp_path, """
        def main() -> None:
            r = threading.RLock()
            try:
                r.acquire(timeout=float("nan"))
            except ValueError as e:
                print("ValueError", e)
    """, status=0)


def test_rlock_refusals(tmp_path: Path):
    assert "aot/thread-api" in refused(tmp_path, """
        def main() -> None:
            r = threading.RLock()
            r.acquire(timeout=None)
    """)
    assert refused(tmp_path, """
        def main() -> None:
            r = threading.RLock()
            print(r._is_owned())
    """)


# --- Semaphore and BoundedSemaphore -----------------------------------------------------------------------------------

def test_semaphore_values_and_errors(tmp_path: Path):
    threaded_diff(tmp_path, """
        def main() -> None:
            ns: list[int] = [-1, 0, 2]
            for n in ns:
                try:
                    s = threading.Semaphore(n)
                    print("made", n, s.acquire(False), s.acquire(False), s.acquire(False))
                except ValueError as e:
                    print("ValueError", e)
            s = threading.Semaphore()
            print(s.acquire(), s.acquire(False), s.acquire(blocking=False))
            ks: list[int] = [0, -1, 1, 3]
            for k in ks:
                try:
                    s.release(k)
                    print("released", k)
                except ValueError as e:
                    print("ValueError", e)
            print(s.acquire(), s.acquire(), s.acquire(), s.acquire(False))
            try:
                s.acquire(False, 0.0)
            except ValueError as e:
                print("ValueError", e)
            try:
                s.acquire(blocking=False, timeout=-1.0)
            except ValueError as e:
                print("ValueError", e)
            s.release()
            print(s.acquire(True, 0.01), s.acquire(timeout=0.01), s.acquire(timeout=-5), s.acquire(True, 0))
            s.release()
            with s as got:
                print("in", got, s.acquire(False))
            print(s.acquire(False))
    """, status=0)


def test_semaphore_huge_timeouts_raise_as_wait_does(tmp_path: Path):
    threaded_diff(tmp_path, """
        def main() -> None:
            s = threading.Semaphore(1)
            xs: list[float] = [1e300, float("inf")]
            print(s.acquire(timeout=0.5))
            for x in xs:
                try:
                    print(s.acquire(timeout=x))
                except OverflowError as e:
                    print("OverflowError", e)
            s.release()
            print(s.acquire(timeout=1e300))
    """, status=0)


@needs_nan_check
def test_semaphore_nan_timeout(tmp_path: Path):
    threaded_diff(tmp_path, """
        def main() -> None:
            s = threading.Semaphore(0)
            try:
                s.acquire(timeout=float("nan"))
            except ValueError as e:
                print("ValueError", e)
            s.release()
            print(s.acquire(timeout=float("nan")))
    """, status=0)


def test_bounded_semaphore_release_too_many(tmp_path: Path):
    threaded_diff(tmp_path, """
        def main() -> None:
            b = threading.BoundedSemaphore(2)
            ks: list[int] = [1, 0, 2, -1]
            for k in ks:
                try:
                    b.release(k)
                    print("released", k)
                except ValueError as e:
                    print("ValueError", e)
            print(b.acquire(), b.acquire(), b.acquire(False))
            b.release(2)
            try:
                b.release()
            except ValueError as e:
                print("ValueError", e)
            z = threading.BoundedSemaphore(0)
            try:
                z.release()
            except ValueError as e:
                print("ValueError", e)
            try:
                threading.BoundedSemaphore(-3)
            except ValueError as e:
                print("ValueError", e)
            with b:
                print(b.acquire(False), b.acquire(False))
            print(b.acquire(False))
            b.release()
            b.release()
            b.release()
    """, status=1)


def test_semaphore_gate_and_pool(tmp_path: Path):
    """A semaphore as a gate (a thread waits for the other's release) and as a pool of two slots: never more than two
    threads inside at once, whatever the interleaving."""
    outcome_lines(tmp_path, """
        def gate_worker(g: threading.Semaphore, out: list[int]) -> None:
            g.acquire()
            out.append(1)


        def pool_worker(pool: threading.BoundedSemaphore, lk: threading.Lock, inside: list[int], k: int) -> None:
            for i in range(20):
                with pool:
                    with lk:
                        inside[0] += 1
                        if inside[0] > inside[1]:
                            inside[1] = inside[0]
                    time.sleep(0.0005)
                    with lk:
                        inside[0] -= 1


        def main() -> None:
            g = threading.Semaphore(0)
            out: list[int] = []
            t = threading.Thread(target=gate_worker, args=(g, out))
            t.start()
            time.sleep(0.05)
            print("before", len(out))
            g.release()
            t.join()
            print("after", len(out))
            pool = threading.BoundedSemaphore(2)
            lk = threading.Lock()
            inside: list[int] = [0, 0]
            ts: list[threading.Thread] = []
            for k in range(5):
                ts.append(threading.Thread(target=pool_worker, args=(pool, lk, inside, k)))
            for x in ts:
                x.start()
            for x in ts:
                x.join()
            print("max", inside[1], "now", inside[0])
    """, lambda line: line in ("before 0", "after 1", "max 2 now 0", "max 1 now 0"), runs=3)


def test_semaphore_timed_acquire_waits_and_gets_it(tmp_path: Path):
    outcome_lines(tmp_path, """
        def releaser(s: threading.Semaphore) -> None:
            time.sleep(0.1)
            s.release()


        def main() -> None:
            s = threading.Semaphore(0)
            t0 = time.monotonic()
            got = s.acquire(timeout=0.2)
            print("t", time.monotonic() - t0, got)
            u = threading.Thread(target=releaser, args=(s,))
            u.start()
            t0 = time.monotonic()
            got = s.acquire(True, 30)
            print("t", time.monotonic() - t0, got)
            u.join()
    """, lambda line: (line.split()[-1] == "False" and _within(0.2)(line)) or (line.split()[-1] == "True" and _within(0.1, 10.0)(line)),
        runs=3)


def test_semaphore_uncaught_error_lines(tmp_path: Path):
    threaded_diff(tmp_path, """
        def main() -> None:
            print("a")
            threading.Semaphore(-1)
    """, status=1)
    threaded_diff(tmp_path, """
        def work(b: threading.BoundedSemaphore) -> None:
            b.release()


        def main() -> None:
            b = threading.BoundedSemaphore(1)
            t = threading.Thread(target=work, args=(b,))
            t.start()
            t.join()
            print("done")
    """, status=0)


def test_semaphore_ambiguous_receiver_is_refused(tmp_path: Path):
    assert "aot/thread-api" in refused(tmp_path, """
        def main() -> None:
            ss: list[threading.Semaphore] = [threading.Semaphore(1)]
            print(ss[0].acquire(False))
            print(ss[0].acquire(timeout=0.1))
    """)


# --- Condition ---------------------------------------------------------------------------------------------------------

def test_condition_unowned_errors_and_timeouts(tmp_path: Path):
    threaded_diff(tmp_path, """
        def tryit(c: threading.Condition, what: int) -> None:
            try:
                if what == 0:
                    print(c.wait())
                elif what == 1:
                    c.notify()
                elif what == 2:
                    c.notify_all()
                elif what == 3:
                    c.notify(2)
                else:
                    print(c.wait(0.01))
            except RuntimeError as e:
                print("RuntimeError", e)


        def main() -> None:
            c = threading.Condition()
            lk = threading.Lock()
            c2 = threading.Condition(lk)
            for w in range(5):
                tryit(c, w)
                tryit(c2, w)
            c.acquire()
            print(c.wait(0), c.wait(-1), c.wait(0.01), c.locked())
            c.notify()
            c.notify(0)
            c.notify(-3)
            c.notify_all()
            c.release()
            c2.acquire()
            print(c2.wait(0.01), lk.locked(), c2.locked())
            c2.release()
            with c:
                print("in", c.wait(0.01))
            with c2 as got:
                print(got, lk.locked())
            print(lk.locked())
    """, status=0)


def test_condition_wait_releases_an_rlock_at_every_depth(tmp_path: Path):
    """`wait` gives an RLock up completely (another thread can take it) and gets the depth back; a notify wakes it."""
    threaded_diff(tmp_path, """
        def notifier(c: threading.Condition, ready: threading.Event, taken: threading.Event) -> None:
            ready.wait()
            with c:
                taken.set()
                c.notify()


        def main() -> None:
            c = threading.Condition()
            ready = threading.Event()
            taken = threading.Event()
            t = threading.Thread(target=notifier, args=(c, ready, taken))
            t.start()
            c.acquire()
            c.acquire()
            c.acquire()
            ready.set()
            print(c.wait(30))
            print(taken.is_set())
            c.release()
            c.release()
            print(c.locked())
            c.release()
            print(c.locked())
            try:
                c.release()
            except RuntimeError as e:
                print("RuntimeError", e)
            t.join()
    """, status=0)


def test_condition_over_lock_released_by_wait(tmp_path: Path):
    threaded_diff(tmp_path, """
        def notifier(c: threading.Condition, lk: threading.Lock, ready: threading.Event) -> None:
            ready.wait()
            lk.acquire()
            c.notify()
            lk.release()


        def main() -> None:
            lk = threading.Lock()
            c = threading.Condition(lk)
            ready = threading.Event()
            t = threading.Thread(target=notifier, args=(c, lk, ready))
            t.start()
            lk.acquire()
            ready.set()
            print(c.wait(30), lk.locked())
            lk.release()
            t.join()
    """, status=0)


def test_condition_producer_consumer_with_wait_loop(tmp_path: Path):
    threaded_diff(tmp_path, """
        class Buf:
            pending: int
            made: int

            def __init__(self) -> None:
                self.pending = 0
                self.made = 0


        def producer(c: threading.Condition, b: Buf, n: int) -> None:
            for i in range(n):
                with c:
                    b.pending = b.pending + 1
                    b.made = b.made + i
                    c.notify()


        def consumer(c: threading.Condition, b: Buf, n: int, out: list[int]) -> None:
            got = 0
            while got < n:
                with c:
                    while b.pending == 0:
                        c.wait()
                    b.pending = b.pending - 1
                    got += 1
            out[0] = got


        def main() -> None:
            c = threading.Condition()
            b = Buf()
            out: list[int] = [0]
            p = threading.Thread(target=producer, args=(c, b, 200))
            q = threading.Thread(target=consumer, args=(c, b, 200, out))
            q.start()
            p.start()
            p.join()
            q.join()
            print(out[0], b.pending, b.made)
    """, status=0)


def test_condition_notify_n_wakes_at_most_n(tmp_path: Path):
    outcome_lines(tmp_path, """
        class Gate:
            woken: int
            open: bool
            waiting: int

            def __init__(self) -> None:
                self.woken = 0
                self.open = False
                self.waiting = 0


        def waiter(c: threading.Condition, g: Gate) -> None:
            with c:
                g.waiting = g.waiting + 1
                got = c.wait(30)
                if got:
                    g.woken = g.woken + 1


        def main() -> None:
            c = threading.Condition()
            g = Gate()
            ts: list[threading.Thread] = []
            for i in range(4):
                ts.append(threading.Thread(target=waiter, args=(c, g)))
            for t in ts:
                t.start()
            while True:
                with c:
                    if g.waiting == 4:
                        break
                time.sleep(0.001)
            time.sleep(0.05)
            with c:
                c.notify(2)
            time.sleep(0.1)
            with c:
                print("woken", g.woken)
                c.notify_all()
            for t in ts:
                t.join()
            print("all", g.woken)
    """, lambda line: line in ("woken 2", "all 4"), runs=3, must={"woken 2", "all 4"})


def test_condition_wait_for_with_a_module_function(tmp_path: Path):
    threaded_diff(tmp_path, """
        flags: list[int] = []


        def ready() -> bool:
            return len(flags) > 0


        def never() -> bool:
            return False


        def setter(c: threading.Condition) -> None:
            time.sleep(0.05)
            with c:
                flags.append(1)
                c.notify_all()


        def main() -> None:
            c = threading.Condition()
            with c:
                print(c.wait_for(never, 0.02), c.wait_for(never, 0), c.wait_for(never, -1.0))
            try:
                c.wait_for(never)
            except RuntimeError as e:
                print("RuntimeError", e)
            t = threading.Thread(target=setter, args=(c,))
            t.start()
            with c:
                print(c.wait_for(ready), c.wait_for(ready, 5))
            t.join()
    """, status=0)


@needs_nan_check
def test_condition_nan_and_huge_timeouts(tmp_path: Path):
    threaded_diff(tmp_path, """
        def main() -> None:
            c = threading.Condition()
            lk = threading.Lock()
            c2 = threading.Condition(lk)
            xs: list[float] = [float("nan"), float("inf"), 1e300, -float("inf")]
            for x in xs:
                with c:
                    c.acquire()
                    try:
                        print(c.wait(x))
                    except ValueError as e:
                        print("ValueError", e)
                    except OverflowError as e:
                        print("OverflowError", e)
                    print(c.locked())
                    c.release()
                with c2:
                    try:
                        print(c2.wait(x))
                    except ValueError as e:
                        print("ValueError", e)
                    except OverflowError as e:
                        print("OverflowError", e)
                    print(lk.locked())
    """, status=0)


def test_condition_refusals(tmp_path: Path):
    assert "aot/thread-api" in refused(tmp_path, """
        def main() -> None:
            c = threading.Condition()
            c.notifyAll()
    """)
    assert "aot/thread-api" in refused(tmp_path, """
        def make() -> threading.Lock:
            return threading.Lock()


        def main() -> None:
            c = threading.Condition(make())
    """)
    assert "aot/thread-api" in refused(tmp_path, """
        def main() -> None:
            c = threading.Condition()
            with c:
                c.wait_for(lambda: True)
    """)
    assert "aot/thread-api" in refused(tmp_path, """
        def ready() -> int:
            return 1


        def main() -> None:
            c = threading.Condition()
            with c:
                c.wait_for(ready)
    """)
    assert "aot/thread-api" in refused(tmp_path, """
        def main() -> None:
            c = threading.Condition()
            print(c._lock)
    """)


# --- Barrier ----------------------------------------------------------------------------------------------------------

def test_barrier_single_party_and_errors(tmp_path: Path):
    threaded_diff(tmp_path, """
        def main() -> None:
            for n in range(-1, 2):
                try:
                    b = threading.Barrier(n)
                    print("made", n, b.parties, b.n_waiting, b.broken)
                    print(b.wait(), b.wait())
                except ValueError as e:
                    print("ValueError", e)
            b = threading.Barrier(1)
            b.abort()
            print(b.broken)
            try:
                b.wait()
            except threading.BrokenBarrierError as e:
                print("broken", repr(str(e)), type(e).__name__, isinstance(e, RuntimeError))
            b.reset()
            print(b.broken, b.wait())
            b2 = threading.Barrier(2)
            try:
                b2.wait(0.01)
            except threading.BrokenBarrierError:
                print("timed out", b2.broken, b2.n_waiting)
            try:
                b2.wait()
            except RuntimeError as e:
                print("RuntimeError", type(e).__name__)
            b2.reset()
            print(b2.broken)
            b3 = threading.Barrier(2, timeout=0.01)
            try:
                b3.wait()
            except threading.BrokenBarrierError:
                print("default timeout", b3.broken)
            b3.reset()
            ts: list[float] = [0.0, -1.0]
            for t in ts:
                try:
                    b3.wait(t)
                except threading.BrokenBarrierError:
                    print("broken by", t)
                b3.reset()
            print(b2.parties)
    """, status=0)


@needs_nan_check
def test_barrier_nan_and_huge_timeouts(tmp_path: Path):
    threaded_diff(tmp_path, """
        def main() -> None:
            b = threading.Barrier(2)
            xs: list[float] = [float("nan"), float("inf"), 1e300]
            for x in xs:
                try:
                    b.wait(x)
                except ValueError as e:
                    print("ValueError", e, b.broken, b.n_waiting)
                except OverflowError as e:
                    print("OverflowError", e, b.broken, b.n_waiting)
    """, status=0)


def test_barrier_trips_returns_indices_and_runs_action_once(tmp_path: Path):
    outcome_lines(tmp_path, """
        trips: list[int] = [0]


        def tripped() -> None:
            print("tripped")


        def party(b: threading.Barrier, rounds: int, lk: threading.Lock, seen: list[int]) -> None:
            for r in range(rounds):
                i = b.wait()
                with lk:
                    seen[i] += 1


        def main() -> None:
            b = threading.Barrier(3, action=tripped)
            lk = threading.Lock()
            seen: list[int] = [0, 0, 0]
            ts: list[threading.Thread] = []
            for k in range(3):
                ts.append(threading.Thread(target=party, args=(b, 4, lk, seen)))
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            print("seen", seen[0], seen[1], seen[2], b.n_waiting, b.broken)
    """, lambda line: line == "tripped" or line == "seen 4 4 4 0 False", runs=3)


def test_barrier_action_error_breaks_it(tmp_path: Path):
    threaded_diff(tmp_path, """
        def bad() -> None:
            raise KeyError("x")


        def main() -> None:
            b = threading.Barrier(1, bad)
            try:
                b.wait()
            except KeyError as e:
                print("KeyError", e, b.broken)
            try:
                b.wait()
            except threading.BrokenBarrierError:
                print("still broken")
    """, status=0)


def test_barrier_timeout_breaks_the_waiting_party_and_the_others(tmp_path: Path):
    outcome_lines(tmp_path, """
        def party(b: threading.Barrier, t: float, lk: threading.Lock, res: list[int]) -> None:
            try:
                b.wait(t)
            except threading.BrokenBarrierError:
                with lk:
                    res[0] += 1


        def main() -> None:
            b = threading.Barrier(3)
            lk = threading.Lock()
            res: list[int] = [0]
            ts: list[threading.Thread] = []
            ts.append(threading.Thread(target=party, args=(b, 0.05, lk, res)))
            ts.append(threading.Thread(target=party, args=(b, 30.0, lk, res)))
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            print("broken", res[0], b.broken)
    """, lambda line: line == "broken 2 True", runs=3)


def test_barrier_uncaught_error_line(tmp_path: Path):
    threaded_diff(tmp_path, """
        def main() -> None:
            b = threading.Barrier(2, timeout=0.01)
            print("go")
            b.wait()
    """, status=1)


def test_barrier_reset_wakes_waiters_with_broken(tmp_path: Path):
    outcome_lines(tmp_path, """
        def party(b: threading.Barrier, lk: threading.Lock, res: list[int]) -> None:
            try:
                b.wait()
            except threading.BrokenBarrierError:
                with lk:
                    res[0] += 1


        def main() -> None:
            b = threading.Barrier(3)
            lk = threading.Lock()
            res: list[int] = [0]
            t = threading.Thread(target=party, args=(b, lk, res))
            t.start()
            while b.n_waiting == 0:
                time.sleep(0.001)
            b.reset()
            t.join()
            print("woken", res[0], b.broken, b.n_waiting)
    """, lambda line: line == "woken 1 False 0", runs=3)


def test_barrier_refusals(tmp_path: Path):
    assert "aot/thread-args" in refused(tmp_path, """
        def main() -> None:
            b = threading.Barrier(2, action=print)
    """)
    assert "aot/thread-api" in refused(tmp_path, """
        def main() -> None:
            b = threading.Barrier(2)
            b.parties = 3
    """)
    assert "aot/thread-api" in refused(tmp_path, """
        def peek(b: threading.Barrier) -> None:
            print(b.n_waiting)


        def act() -> None:
            print("a")
            peek(threading.Barrier(1))


        def main() -> None:
            b = threading.Barrier(1, action=act)
    """)


# --- where the objects may live -----------------------------------------------------------------------------------------

def test_sync_objects_as_fields_list_elements_and_module_slots(tmp_path: Path):
    """The five are values like a Lock: a field of an instance, an element of a list, a module slot read by a thread
    target, and an argument of a thread."""
    threaded_diff(tmp_path, """
        gate = threading.Semaphore(0)
        cv = threading.Condition()
        flags: list[int] = [0]


        class Pool:
            sem: threading.BoundedSemaphore
            rl: threading.RLock

            def __init__(self, n: int) -> None:
                self.sem = threading.BoundedSemaphore(n)
                self.rl = threading.RLock()

            def work(self) -> int:
                with self.sem:
                    with self.rl:
                        with self.rl:
                            return 7


        def slot_worker() -> None:
            with cv:
                flags[0] = 1
                cv.notify_all()
            gate.release()


        def main() -> None:
            p = Pool(2)
            print(p.work())
            rl = p.rl
            sem = p.sem
            print(rl.locked(), sem.acquire(False))
            rs: list[threading.RLock] = []
            rs.append(threading.RLock())
            rs.append(threading.RLock())
            for r in rs:
                with r:
                    print(r.locked())
            t = threading.Thread(target=slot_worker)
            t.start()
            gate.acquire()
            with cv:
                while flags[0] == 0:
                    cv.wait()
            t.join()
            print("done", flags[0])
    """, status=0)


def test_new_runtime_functions_take_no_container_lock():
    """L1 to L3 for what T1e adds to tp_aot_thread.h: the condition, the recursive lock and the monitor's `notify_n` call no
    container lock (they take their own mutex, which is a leaf too: nothing is called under it)."""
    import re as _re
    text = (Path(__file__).resolve().parents[2] / "main/python/typedpython/runtime/tp_aot_thread.h").read_text(encoding="utf-8")
    for fn in ("tpa_cond_wait", "tpa_cond_notify", "tpa_lock_release_save", "tpa_lock_acquire_restore", "tpa_qmon_notify_n"):
        at = text.index(f" {fn}(")
        body = text[at:text.index("\n}\n", at)]
        assert not _re.search(r"\btpa_lock_obj2?\(|\btpa_hold_io2?\(|__lock\(|\btpf_", body), fn


def test_t1e_c_compiles_for_windows_with_mingw(tmp_path: Path):
    import shutil
    import subprocess
    import textwrap

    from test_aot_tier_s1 import _write
    from typedpython import aot
    from typedpython.aot import cc as cc_mod
    from test_aot_tier_t1a import HEAD, MAIN
    mingw = "x86_64-w64-mingw32-gcc"
    if shutil.which(mingw) is None:
        pytest.skip("needs the MinGW-w64 cross compiler")
    src = _write(tmp_path, HEAD + textwrap.dedent('''
        def tripped() -> None:
            print("t")


        def work(r: threading.RLock, c: threading.Condition, s: threading.BoundedSemaphore, b: threading.Barrier) -> None:
            with r:
                with r:
                    with c:
                        c.wait(0.01)
                        c.notify(2)
            print(s.acquire(True, 0.5), c.wait_for(tripped_flag, 0.01))
            s.release()
            b.wait(1.0)


        def tripped_flag() -> bool:
            return True


        def main() -> None:
            r = threading.RLock()
            c = threading.Condition(r)
            s = threading.BoundedSemaphore(1)
            b = threading.Barrier(1, tripped)
            t = threading.Thread(target=work, args=(r, c, s, b))
            t.start()
            t.join()
    ''').lstrip() + MAIN)
    c_file = tmp_path / "w.c"
    c_file.write_text(aot.generate(src), encoding="utf-8")
    r = subprocess.run([mingw, "-std=c11", "-fsyntax-only", "-Wno-unknown-pragmas", "-Werror=implicit-function-declaration",
                        f"-I{cc_mod.RUNTIME_DIR}", str(c_file)], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr[-3000:]


def test_unnamed_classes_add_nothing_to_a_program(tmp_path: Path):
    """A program that names none of the five generates the C it did before (no class, no native)."""
    from test_aot_tier_s1 import _write
    from test_aot_tier_t1a import HEAD, MAIN
    from typedpython import aot
    src = _write(tmp_path, HEAD + "def main() -> None:\n    lk = threading.Lock()\n    lk.acquire()\n    lk.release()\n" + MAIN)
    c = aot.generate(src)
    for name in ("tpa_cond", "RLock", "Semaphore", "Barrier", "tpa_qmon_notify_n"):
        assert name not in c.replace("tpa_cond_t", ""), name
