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
