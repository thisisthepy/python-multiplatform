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
        def make() -> threading.Semaphore:
            return threading.Semaphore(1)


        def main() -> None:
            s = make()
            print(s.acquire(False))
            print(s.acquire(timeout=0.1))
    """)
