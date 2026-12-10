"""TypedPython AOT, tier T step 1d (PR-T1d, #443): timed waits (`Thread.join(timeout)`, `Lock.acquire(blocking, timeout)`,
`Event.wait(timeout)`) and the `queue` module (`Queue`, `LifoQueue`, `PriorityQueue`, `SimpleQueue`, `Empty`, `Full`,
`ShutDown`) (docs/design/typedpython-aot.md 4.4.2; agent proposal, not owner-confirmed).

Every program is checked against the reference CPython (the free-threaded 3.15t): `threaded_diff` for a result no
interleaving changes, `outcome_lines` for a racy or timed program, whose every output line must satisfy a predicate written
from the language semantics and checked against CPython samples first (a timeout is judged as "returned after at least
the timeout, and not much later"). The C of the timed waits and of the queue monitor is also compiled for Windows with
MinGW (test_aot_tier_t1c.py `test_threaded_c_compiles_for_windows_with_mingw`).

Red before T1d: `join(timeout)`, `acquire(timeout=)` and `Event.wait(timeout)` were `aot/thread-api`, and `import queue`
was `aot/import`. `Event.wait()` waited for the flag instead of for a `set`, so a `set` followed at once by a `clear`
could leave a waiter blocked for ever (CPython's waiter returns True).
"""
from __future__ import annotations

from pathlib import Path

import pytest

from test_aot_tier_t1a import refused, threaded_diff
from test_aot_tier_t1c import outcome_lines


def _within(lo: float, hi: float = 5.0):
    """The predicate of a timed line `<label> <elapsed> <result>`: the elapsed time is at least `lo` (less a clock tick
    of the coarsest platform clock) and below `hi`."""
    def legal(line: str) -> bool:
        parts = line.split()
        if len(parts) < 2 or parts[0] != "t":
            return True
        el = float(parts[1])
        return lo - 0.05 <= el < hi
    return legal


# --- timed waits ------------------------------------------------------------------------------------------------------

def test_lock_acquire_timeout_forms(tmp_path: Path):
    """Every form and every checked error of `Lock.acquire(blocking, timeout)`, measured on CPython 3.15t: -1 is the
    default (no timeout), another negative timeout and a timeout with `blocking=False` are ValueErrors, NaN is a
    ValueError, a timeout past the 64-bit nanosecond clock an OverflowError, a held lock gives False after the timeout."""
    threaded_diff(tmp_path, """
        def acq(lk: threading.Lock, b: bool, t: float) -> None:
            try:
                print(lk.acquire(b, t))
            except ValueError as e:
                print("ValueError", e)
            except OverflowError as e:
                print("OverflowError", e)


        def main() -> None:
            lk = threading.Lock()
            print(lk.acquire(True, -1))
            print(lk.acquire(timeout=0.05), lk.acquire(False), lk.acquire(blocking=False, timeout=-1), lk.acquire(True, 0))
            blocking: list[float] = [-2.0, -0.5, -1.0000000001, float("nan"), 1e300, float("inf"), 9223372037.5, 0.0]
            for x in blocking:
                acq(lk, True, x)
            other: list[float] = [1.0, -2.0, 0.0, -1.0]
            for x in other:
                acq(lk, False, x)
            lk.release()
            k = 2
            print(lk.acquire(True, k), lk.locked())
            lk.release()
            flag = False
            print(lk.acquire(flag), lk.acquire(blocking=flag))
    """, status=0)


def test_lock_acquire_timeout_waits_then_gives_up(tmp_path: Path):
    outcome_lines(tmp_path, """
        def main() -> None:
            lk = threading.Lock()
            lk.acquire()
            t0 = time.monotonic()
            got = lk.acquire(timeout=0.2)
            print("t", time.monotonic() - t0, got)
    """, _within(0.2), runs=3)


def test_lock_acquire_timeout_gets_a_lock_released_in_time(tmp_path: Path):
    """A timed acquire of a lock another thread releases before the timeout returns True."""
    outcome_lines(tmp_path, """
        def opener(lk: threading.Lock) -> None:
            time.sleep(0.1)
            lk.release()


        def main() -> None:
            lk = threading.Lock()
            lk.acquire()
            t = threading.Thread(target=opener, args=(lk,))
            t.start()
            t0 = time.monotonic()
            got = lk.acquire(True, 30)
            print("t", time.monotonic() - t0, got)
            t.join()
    """, lambda line: line.split()[-1] == "True" and _within(0.1, 10.0)(line), runs=3)


def test_event_wait_timeout_returns_the_flag(tmp_path: Path):
    threaded_diff(tmp_path, """
        def setter(ev: threading.Event) -> None:
            ev.set()


        def wait(ev: threading.Event, t: float) -> None:
            try:
                print(ev.wait(t))
            except OverflowError as e:
                print("OverflowError", e)


        def main() -> None:
            ev = threading.Event()
            print(ev.wait(0.01), ev.wait(-1), ev.wait(0), ev.wait(float("nan")))
            big: list[float] = [1e300, float("inf"), 9.3e9]
            for x in big:
                wait(ev, x)
            th = threading.Thread(target=setter, args=(ev,))
            th.start()
            print(ev.wait(30), ev.wait(timeout=-1), ev.wait(1e300), ev.wait(timeout=None))
            th.join()
            ev.clear()
            k = 0
            print(ev.wait(k))
    """, status=0)


def test_event_wait_timeout_waits(tmp_path: Path):
    outcome_lines(tmp_path, """
        def main() -> None:
            ev = threading.Event()
            t0 = time.monotonic()
            got = ev.wait(0.2)
            print("t", time.monotonic() - t0, got)
    """, lambda line: line.endswith("False") and _within(0.2)(line), runs=3)


def test_event_wait_returns_after_a_set_even_when_cleared_at_once(tmp_path: Path):
    """CPython's `Event.wait()` returns whether the waiter was notified: a `set` followed at once by a `clear` still wakes
    it with True. (Red before T1d: the waiter looped on the flag, saw it down again and waited for ever.)"""
    threaded_diff(tmp_path, """
        def waiter(ev: threading.Event, started: threading.Lock, out: list[bool]) -> None:
            started.release()
            out.append(ev.wait())


        def main() -> None:
            for i in range(5):
                ev = threading.Event()
                started = threading.Lock()
                started.acquire()
                out: list[bool] = []
                t = threading.Thread(target=waiter, args=(ev, started, out))
                t.start()
                started.acquire()
                time.sleep(0.05)
                ev.set()
                ev.clear()
                t.join()
                print(out, ev.is_set())
    """, status=0)


def test_join_timeout_forms(tmp_path: Path):
    """`join(timeout)` returns None whether or not the thread ended; a negative timeout is 0; NaN is a ValueError and a
    timeout past the clock an OverflowError, even for a thread that has ended (measured on CPython 3.15t); the
    RuntimeErrors of `join()` come first."""
    threaded_diff(tmp_path, """
        def slow(ev: threading.Event) -> None:
            ev.wait()


        def join(t: threading.Thread, timeout: float) -> None:
            try:
                t.join(timeout)
                print("returned")
            except RuntimeError as e:
                print("RuntimeError", e)
            except ValueError as e:
                print("ValueError", e)
            except OverflowError as e:
                print("OverflowError", e)


        def main() -> None:
            ev = threading.Event()
            t = threading.Thread(target=slow, args=(ev,))
            join(t, 0.5)
            t.start()
            running: list[float] = [0.01, -5.0, 0.0, float("nan"), 1e300, float("inf")]
            for x in running:
                join(t, x)
            ev.set()
            t.join(timeout=None)
            ended: list[float] = [-1e300, float("nan"), 1e300, 0.0, 3.0]
            for x in ended:
                join(t, x)
            k = 3
            t.join(k)
            print("done")
    """, status=0)


def test_join_timeout_waits_for_a_running_thread(tmp_path: Path):
    outcome_lines(tmp_path, """
        def slow(ev: threading.Event) -> None:
            ev.wait()


        def main() -> None:
            ev = threading.Event()
            ts: list[threading.Thread] = []
            ts.append(threading.Thread(target=slow, args=(ev,)))
            for t in ts:
                t.start()
                t0 = time.monotonic()
                t.join(0.2)
                print("t", time.monotonic() - t0)
            ev.set()
            for t in ts:
                t.join(30)
            print("joined")
    """, _within(0.2), runs=3)


THREAD_API_T1D = [
    ("acquire_timeout_none", "def main() -> None:\n    lk = threading.Lock()\n    lk.acquire(timeout=None)\n"),
    ("acquire_three", "def main() -> None:\n    lk = threading.Lock()\n    lk.acquire(True, 1.0, 2)\n"),
    ("join_two", "def f() -> None:\n    pass\n\n\ndef main() -> None:\n    t = threading.Thread(target=f)\n    t.start()\n"
                 "    t.join(1.0, 2.0)\n"),
    ("wait_two", "def main() -> None:\n    e = threading.Event()\n    e.wait(1.0, 2.0)\n"),
    ("acquire_kw_order", "def g() -> float:\n    return 1.0\n\n\ndef h() -> bool:\n    return True\n\n\n"
                         "def main() -> None:\n    lk = threading.Lock()\n    lk.acquire(timeout=g(), blocking=h())\n"),
]


@pytest.mark.parametrize("case", THREAD_API_T1D, ids=[c[0] for c in THREAD_API_T1D])
def test_refused_timed_forms(tmp_path: Path, case):
    assert "aot/thread-api" in refused(tmp_path, case[1])
