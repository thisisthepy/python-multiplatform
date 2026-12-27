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

import threading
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
            print(ev.wait(0.01), ev.wait(-1), ev.wait(0))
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



def _nan_timeout_raises() -> bool:
    """CPython 3.15.2 rejects a NaN timeout of `Condition.wait` (its waiter's `acquire` raises ValueError); 3.15.0rc1 tried
    the waiter once and gave False. The AOT runtime follows 3.15.2, the release the CI runs."""
    try:
        threading.Event().wait(float("nan"))
    except ValueError:
        return True
    return False


@pytest.mark.skipif(not _nan_timeout_raises(), reason="this CPython predates 3.15.2's NaN check in Condition.wait")
def test_nan_timeouts_raise_as_cpython_3_15_2(tmp_path: Path):
    """CI 48681479052 (CPython 3.15.2): `Event.wait(nan)` raised ValueError in CPython and gave False in AOT. A set Event
    still answers True without looking at the timeout; a queue's timed get and put wait with the NaN remaining time."""
    threaded_diff(tmp_path, """
        import queue


        def main() -> None:
            ev = threading.Event()
            nan = float("nan")
            try:
                print(ev.wait(nan))
            except ValueError as e:
                print("ValueError", e)
            ev.set()
            print(ev.wait(nan))
            q: queue.Queue[int] = queue.Queue(1)
            try:
                print(q.get(True, nan))
            except ValueError as e:
                print("ValueError", e)
            q.put(1)
            try:
                q.put(2, True, nan)
            except ValueError as e:
                print("ValueError", e)
            print(q.get(True, nan))
            s: queue.SimpleQueue[int] = queue.SimpleQueue()
            try:
                print(s.get(True, nan))
            except ValueError as e:
                print("ValueError", e)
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


def test_a_shared_list_printed_in_a_loop_keeps_no_copy(tmp_path: Path):
    """The text of a list another thread may change is made from a copy under the list's lock. (Red before: each turn of
    the loop left the copy of the turn before; the leak checker of the ASan job sees it.)"""
    threaded_diff(tmp_path, """
        def add(xs: list[int], ys: list[float], zs: list[str]) -> None:
            xs.append(1)
            ys.append(0.5)
            zs.append("z")


        def main() -> None:
            xs: list[int] = []
            ys: list[float] = []
            zs: list[str] = []
            for i in range(4):
                t = threading.Thread(target=add, args=(xs, ys, zs))
                t.start()
                t.join()
                print(xs, ys, zs)
                print(str(xs) + f"{ys} {zs}")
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


# --- queue ------------------------------------------------------------------------------------------------------------

def test_queue_producer_consumer_task_done_join(tmp_path: Path):
    """A bounded `Queue` between two threads: back pressure (`maxsize` 3), `task_done` and `join`, in order."""
    threaded_diff(tmp_path, """
        import queue


        def producer(q: queue.Queue[int], n: int) -> None:
            for i in range(n):
                q.put(i)
            q.put(-1)


        def consumer(q: queue.Queue[int], out: list[int]) -> None:
            while True:
                x = q.get()
                if x < 0:
                    q.task_done()
                    break
                out.append(x)
                q.task_done()


        def main() -> None:
            q: queue.Queue[int] = queue.Queue(3)
            out: list[int] = []
            p = threading.Thread(target=producer, args=(q, 500))
            c = threading.Thread(target=consumer, args=(q, out))
            p.start()
            c.start()
            p.join()
            q.join()
            c.join()
            ok = True
            for i in range(500):
                if out[i] != i:
                    ok = False
            print(len(out), sum(out), ok, q.qsize(), q.empty(), q.full(), q.maxsize)
    """, status=0)


def test_queue_orders(tmp_path: Path):
    """LIFO, the heap order of `PriorityQueue` (`heapq`'s: equal keys and -0.0 as CPython orders them; tuples of int and
    str) and `SimpleQueue`, all imported both ways."""
    threaded_diff(tmp_path, """
        import queue
        from queue import LifoQueue, PriorityQueue, SimpleQueue


        def main() -> None:
            lq: LifoQueue[str] = LifoQueue()
            for s in ["a", "b", "c"]:
                lq.put(s)
            print(lq.get(), lq.get(), lq.get(), lq.empty())
            pq: PriorityQueue[float] = PriorityQueue()
            fs: list[float] = [3.0, 1.0, 2.0, 0.0, -0.0, 1.0, 0.5]
            for f in fs:
                pq.put(f)
            for _ in range(7):
                print(pq.get())
            tq: queue.PriorityQueue[tuple[int, str]] = queue.PriorityQueue()
            tq.put((2, "b"))
            tq.put((1, "z"))
            tq.put((2, "a"))
            tq.put((1, "y"))
            for _ in range(4):
                k, v = tq.get()
                print(k, v)
            iq: queue.PriorityQueue[int] = queue.PriorityQueue()
            xs: list[int] = [5, 3, 9, 1, 7, 3, 0, 8, 2, 6, 4]
            for x in xs:
                iq.put(x)
            print([iq.get() for _ in range(11)])
            sq: SimpleQueue[int] = SimpleQueue()
            sq.put(5)
            sq.put_nowait(6)
            sq.put(7, False, 1.0)
            print(sq.get(), sq.get_nowait(), sq.get(False), sq.qsize(), sq.empty())
            fq: queue.Queue[str] = queue.Queue()
            for i in range(100):
                fq.put(str(i))
            got = ""
            for i in range(60):
                got = fq.get()
            for i in range(100, 130):
                fq.put(str(i))
            print(got, fq.qsize(), fq.get())
    """, status=0)


def test_queue_full_empty_and_shutdown(tmp_path: Path):
    """`Full` and `Empty` from the non-blocking and timed forms, both `shutdown` forms, `task_done` called too often, the
    exceptions' repr and str, and a negative `maxsize` (unbounded)."""
    threaded_diff(tmp_path, """
        import queue
        from queue import Empty, Full, ShutDown


        def main() -> None:
            bq: queue.Queue[int] = queue.Queue(maxsize=1)
            bq.put(1)
            try:
                bq.put_nowait(2)
            except Full as e:
                print("full", repr(e), str(e), bq.full())
            try:
                bq.put(2, timeout=0.01)
            except queue.Full:
                print("full again")
            try:
                bq.put(2, False)
            except Full:
                print("full nowait")
            bq.shutdown()
            print(bq.is_shutdown)
            try:
                bq.put(3)
            except ShutDown as e:
                print("shutdown", repr(e))
            print(bq.get())
            try:
                bq.get()
            except queue.ShutDown:
                print("drained")
            iq: queue.Queue[int] = queue.Queue()
            iq.put(1)
            iq.put(2)
            iq.shutdown(immediate=True)
            print(iq.qsize())
            try:
                iq.task_done()
            except ValueError as e:
                print(e)
            iq.join()
            eq: queue.LifoQueue[int] = queue.LifoQueue()
            try:
                eq.get_nowait()
            except Empty as e:
                print("empty", repr(e), str(e))
            try:
                eq.get(timeout=0.01)
            except Empty:
                print("empty again")
            nq: queue.Queue[int] = queue.Queue(-5)
            for i in range(10):
                nq.put(i)
            print(nq.full(), nq.qsize())
    """, status=0)


def test_queue_timeout_checks(tmp_path: Path):
    """The checked timeouts, as CPython 3.15t reports them: a negative timeout of a blocking get (also on a queue with
    items) and of a blocking put that must wait are ValueErrors, a timeout of `block=False` is ignored, `SimpleQueue`'s get
    converts its timeout first (NaN a ValueError, a huge one an OverflowError) even with items."""
    threaded_diff(tmp_path, """
        import queue


        def get(q: queue.Queue[int], b: bool, x: float) -> None:
            try:
                print(q.get(b, x))
            except ValueError as e:
                print("ValueError", e)
            except OverflowError as e:
                print("OverflowError", e)
            except queue.Empty:
                print("Empty")


        def sget(q: queue.SimpleQueue[int], b: bool, x: float) -> None:
            try:
                print(q.get(b, x))
            except ValueError as e:
                print("ValueError", e)
            except OverflowError as e:
                print("OverflowError", e)
            except queue.Empty:
                print("Empty")


        def main() -> None:
            q: queue.Queue[int] = queue.Queue(1)
            xs: list[float] = [-1.0, -0.5, 0.0, 1e300, float("inf")]
            for x in xs:
                get(q, True, x)
                get(q, False, x)
            q.put(1)
            get(q, True, -1.0)
            get(q, False, -1.0)
            try:
                q.put(2, True, -1.0)
            except ValueError as e:
                print("ValueError", e)
            try:
                q.put(2, False, -1.0)
            except queue.Full:
                print("Full")
            print(q.get(True, 0.0))
            sq: queue.SimpleQueue[int] = queue.SimpleQueue()
            ys: list[float] = [-1.0, float("nan"), 1e300, 0.0, 0.001]
            for x in ys:
                sget(sq, True, x)
                sget(sq, False, x)
            sq.put(4)
            for x in ys:
                sq.put(4)
                sget(sq, True, x)
    """, status=0)


@pytest.mark.parametrize("which", ["empty", "full", "shutdown", "simple"])
def test_queue_uncaught(tmp_path: Path, which: str):
    """An uncaught queue exception ends the program as CPython's does: `_queue.Empty` (the C module's class), `queue.Full`
    and `queue.ShutDown` on the last stderr line, status 1."""
    body = {
        "empty": "    q: queue.Queue[int] = queue.Queue()\n    q.get(timeout=0.01)\n",
        "full": "    q: queue.Queue[int] = queue.Queue(1)\n    q.put(1)\n    q.put_nowait(2)\n",
        "shutdown": "    q: queue.LifoQueue[str] = queue.LifoQueue()\n    q.shutdown()\n    q.put(\"x\")\n",
        "simple": "    q: queue.SimpleQueue[float] = queue.SimpleQueue()\n    print(q.empty())\n    q.get(False)\n",
    }[which]
    threaded_diff(tmp_path, "import queue\n\n\ndef main() -> None:\n" + body, status=1)


def test_queue_get_timeout_waits(tmp_path: Path):
    """A timed get of an empty queue raises Empty after the timeout; a timed put of a full one raises Full after it; a
    get whose item comes from another thread in time returns it."""
    outcome_lines(tmp_path, """
        import queue


        def later(q: queue.Queue[int]) -> None:
            time.sleep(0.1)
            q.put(7)


        def main() -> None:
            q: queue.Queue[int] = queue.Queue(1)
            t0 = time.monotonic()
            try:
                q.get(timeout=0.2)
            except queue.Empty:
                print("t", time.monotonic() - t0, "empty")
            q.put(1)
            t0 = time.monotonic()
            try:
                q.put(2, timeout=0.2)
            except queue.Full:
                print("t", time.monotonic() - t0, "full")
            q.get()
            th = threading.Thread(target=later, args=(q,))
            t0 = time.monotonic()
            th.start()
            print("got", q.get(timeout=10.0))
            th.join()
            sq: queue.SimpleQueue[int] = queue.SimpleQueue()
            t0 = time.monotonic()
            try:
                sq.get(True, 0.2)
            except queue.Empty:
                print("t", time.monotonic() - t0, "sq empty")
    """, _within(0.2), runs=3)


def test_queue_element_kinds(tmp_path: Path):
    """A queue holds instances (passed between threads), bool, Lock, Event, queues, lists and dicts."""
    threaded_diff(tmp_path, """
        import queue


        class Job:
            n: int
            name: str

            def __init__(self, n: int, name: str) -> None:
                self.n = n
                self.name = name


        def work(jobs: queue.Queue[Job], done: queue.Queue[str]) -> None:
            while True:
                j = jobs.get()
                if j.n < 0:
                    break
                done.put(j.name + "!" + str(j.n * 2))


        def main() -> None:
            jobs: queue.Queue[Job] = queue.Queue()
            done: queue.Queue[str] = queue.Queue()
            t = threading.Thread(target=work, args=(jobs, done))
            t.start()
            for i in range(3):
                jobs.put(Job(i, "j" + str(i)))
            jobs.put(Job(-1, "end"))
            t.join()
            while not done.empty():
                print(done.get())
            bq: queue.LifoQueue[bool] = queue.LifoQueue()
            bq.put(True)
            bq.put(False)
            print(bq.get(), bq.get())
            lk_q: queue.Queue[threading.Lock] = queue.Queue()
            lk_q.put(threading.Lock())
            lk = lk_q.get()
            print(lk.acquire(False), lk.locked())
            ev_q: queue.SimpleQueue[threading.Event] = queue.SimpleQueue()
            ev_q.put(threading.Event())
            ev = ev_q.get()
            print(ev.is_set())
            qq: queue.Queue[queue.Queue[int]] = queue.Queue()
            inner: queue.Queue[int] = queue.Queue()
            inner.put(7)
            qq.put(inner)
            i2 = qq.get()
            print(i2.get())
            lq: queue.Queue[list[int]] = queue.Queue()
            xs: list[int] = [1, 2]
            lq.put(xs)
            ys = lq.get()
            ys.append(3)
            print(xs)
            dq: queue.Queue[dict[str, int]] = queue.Queue()
            dq.put({"a": 1})
            print(dq.get())
    """, status=0)


def test_queue_bytes_optional_str_and_set_elements(tmp_path: Path):
    """#443 T1d: a queue of `bytes`, of `str | None` and of sets, in every family, between threads (red before: each was
    aot/thread-queue-type, the AOT mode had no list field of those kinds). A set put into a queue is shared with the
    thread that gets it: the consumer's `add` is seen by the producer after `join`."""
    threaded_diff(tmp_path, """
        import queue


        def work(q: queue.Queue[bytes], r: queue.Queue[str | None], sets: queue.Queue[set[int]],
                 counts: queue.SimpleQueue[int]) -> None:
            while True:
                b = q.get()
                if b == b"":
                    r.put(None)
                    break
                r.put(b.decode() + "!")
            while True:
                s = sets.get()
                if len(s) == 0:
                    break
                s.add(100)
                counts.put(len(s))


        def main() -> None:
            q: queue.Queue[bytes] = queue.Queue()
            r: queue.Queue[str | None] = queue.Queue()
            sets: queue.Queue[set[int]] = queue.Queue()
            counts: queue.SimpleQueue[int] = queue.SimpleQueue()
            t = threading.Thread(target=work, args=(q, r, sets, counts))
            t.start()
            for x in [b"a", b"bc", b""]:
                q.put(x)
            kept: set[int] = {1, 2}
            sets.put(kept)
            sets.put({5})
            empty: set[int] = set()
            sets.put(empty)
            t.join()
            while not r.empty():
                print(r.get())
            print(counts.get(), counts.get(), 100 in kept, len(kept))
            lq: queue.LifoQueue[bytes] = queue.LifoQueue(3)
            lq.put(b"x")
            lq.put(b"")
            print(lq.get(), lq.get(), lq.empty())
            sq: queue.SimpleQueue[str | None] = queue.SimpleQueue()
            sq.put("s")
            sq.put(None)
            print(sq.get(), sq.get(), sq.qsize())
            oq: queue.LifoQueue[str | None] = queue.LifoQueue()
            oq.put(None)
            oq.put("x")
            print(oq.get(), oq.get(), oq.qsize())
            names: queue.SimpleQueue[set[str]] = queue.SimpleQueue()
            names.put({"a"})
            names.put({"b", "c"})
            g1 = names.get()
            g2 = names.get()
            print("a" in g1, len(g2), "c" in g2)
            bs: queue.Queue[set[bytes]] = queue.Queue()
            bs.put({b"k"})
            g3 = bs.get()
            print(b"k" in g3, bs.qsize())
    """, status=0)


def test_priority_queue_orders_bytes_float_tuples_and_sets(tmp_path: Path):
    """#443 T1d: a PriorityQueue of bytes (lexicographic), of tuples with float elements (CPython's tuple order: -0.0
    equals 0.0, so the next element decides; infinities; a NaN against a number orders False either way) and of sets
    (`<` is the proper subset test; the heap makes CPython's comparisons in CPython's order, so the same items come out).
    Red before: bytes and sets were aot/thread-queue-type, a tuple with a float was aot/identity."""
    threaded_diff(tmp_path, """
        import queue


        def main() -> None:
            pb: queue.PriorityQueue[bytes] = queue.PriorityQueue()
            for x in [b"b", b"a", b"ab", b"", b"\\xff", b"A"]:
                pb.put(x)
            while not pb.empty():
                print(pb.get())
            q: queue.PriorityQueue[tuple[float, str]] = queue.PriorityQueue()
            q.put((2.5, "x"))
            q.put((1.0, "z"))
            q.put((1.0, "a"))
            q.put((-0.0, "m"))
            q.put((0.0, "b"))
            q.put((float("inf"), "i"))
            q.put((-float("inf"), "j"))
            while not q.empty():
                p, s = q.get()
                print(p, s)
            r: queue.PriorityQueue[tuple[int, float, str]] = queue.PriorityQueue()
            r.put((1, float("nan"), "a"))
            r.put((0, 2.0, "b"))
            r.put((1, 0.5, "c"))
            r.put((2, float("nan"), "d"))
            r.put((1, 0.5, "b"))
            while not r.empty():
                a, b, c = r.get()
                print(a, b, c)
            f: queue.PriorityQueue[float] = queue.PriorityQueue()
            f.put(3.0)
            f.put(-1.0)
            f.put(0.5)
            print(f.get(), f.get(), f.get())
            ps: queue.PriorityQueue[set[int]] = queue.PriorityQueue()
            ps.put({1, 2})
            ps.put({1})
            ps.put({3})
            ps.put({1, 2, 3})
            ps.put({2})
            while not ps.empty():
                g = ps.get()
                print(len(g), 1 in g, 2 in g, 3 in g)
    """, status=0)


def test_priority_queue_two_nans_at_one_position_stop_the_program(tmp_path: Path):
    """#443 T1d, measured on CPython 3.15t first: tuples compare each pair by identity first, so two NaNs at one position
    are equal when they are one float object (the next element decides) and unequal otherwise (the order is False). The
    heap order of `(nan, i)` items differs between a shared NaN and fresh ones. A compiled program does not track which,
    so it stops with `aot/identity` on standard error (status 1) at the first such comparison, after the output before
    it; a NaN against a number is ordered as CPython orders it (the test above)."""
    from test_aot_tier_t1a import _env, _need_cc, _py, _write, HEAD as T_HEAD, MAIN as T_MAIN
    import subprocess
    import textwrap
    from typedpython import aot
    _need_cc()
    src = _write(tmp_path, T_HEAD + textwrap.dedent("""
        import queue


        def main() -> None:
            nan = float("nan")
            q: queue.PriorityQueue[tuple[float, int]] = queue.PriorityQueue()
            q.put((nan, 1))
            print("one")
            q.put((nan, 2))
            print("two")
            out: list[int] = []
            while not q.empty():
                x, i = q.get()
                out.append(i)
            print(out)
    """).lstrip() + T_MAIN)
    py = _py(src, [])
    assert py.returncode == 0 and py.stdout.replace(b"\r\n", b"\n") == b"one\ntwo\n[1, 2]\n", py
    exe = aot.build(src, tmp_path / "prog_bin")
    nat = subprocess.run([str(exe)], capture_output=True, env=_env(), timeout=60)
    assert nat.returncode == 1, (nat.returncode, nat.stderr[-800:])
    assert nat.stdout.replace(b"\r\n", b"\n") == b"one\n", nat.stdout      # (the first put compares nothing)
    assert b"aot/identity" in nat.stderr and b"NaN" in nat.stderr, nat.stderr[-800:]


def test_queue_item_is_shared_with_the_consumer(tmp_path: Path):
    """#443 T1d: an item `put` into a queue reaches every thread that holds the queue, so a dict or set item is a shared
    container (R4) and its operations in the consumer take its in-object lock. Red before: the escape analysis did not
    follow a call of a queue's method into the prelude, so the item stayed local and the consumer's `add` ran unlocked."""
    from test_aot_tier_t1a import _write, HEAD as T_HEAD, MAIN as T_MAIN
    import textwrap
    from typedpython import aot
    src = _write(tmp_path, T_HEAD + textwrap.dedent("""
        import queue


        def work(q: queue.Queue[set[int]], d: queue.Queue[dict[str, int]]) -> None:
            s = q.get()
            s.add(1)
            m = d.get()
            m["k"] = 2


        def main() -> None:
            q: queue.Queue[set[int]] = queue.Queue()
            d: queue.Queue[dict[str, int]] = queue.Queue()
            t = threading.Thread(target=work, args=(q, d))
            t.start()
            kept: set[int] = {0}
            q.put(kept)
            dk: dict[str, int] = {}
            d.put(dk)
            t.join()
            print(len(kept), dk)
    """).lstrip() + T_MAIN)
    report = aot.explain_shared(src)
    assert "kept = set -> heap-rc (shared) [R4" in report, report
    assert "dk = dict -> heap-rc (shared) [R4" in report, report
    c = aot.generate(src)
    import re
    start = re.search(r"static int tpf_work\([^;{]*\)\n\{", c)
    assert start is not None
    work = c[start.start():]
    work = work[:work.index("\n}\n")]
    assert "tpa_hold_io(TPA_IO(v_s), v_s);" in work and "tpa_hold_io(TPA_IO(v_m), v_m);" in work, work[-3000:]


QUEUE_REFUSED = [
    ("untyped", "aot/thread-queue-type", "def main() -> None:\n    q = queue.Queue()\n    q.put(1)\n"),
    ("family_mismatch", "aot/thread-queue-type", "def main() -> None:\n    q: queue.Queue[int] = queue.LifoQueue()\n"),
    ("priority_instance", "aot/thread-queue-type",
     "class P:\n    n: int\n\n    def __init__(self) -> None:\n        self.n = 1\n\n\n"
     "def main() -> None:\n    q: queue.PriorityQueue[P] = queue.PriorityQueue()\n"),
    ("priority_dict", "aot/thread-queue-type",
     "def main() -> None:\n    q: queue.PriorityQueue[dict[str, int]] = queue.PriorityQueue()\n"),
    ("priority_optional_str", "aot/thread-queue-type",
     "def main() -> None:\n    q: queue.PriorityQueue[str | None] = queue.PriorityQueue()\n"),
    ("subclass", "aot/thread-api",
     "class Q(queue.Queue[int]):\n    pass\n\n\ndef main() -> None:\n    q = Q()\n"),
    ("internals", "aot/thread-api", "def main() -> None:\n    q: queue.Queue[int] = queue.Queue()\n    print(q.mutex)\n"),
    ("simple_maxsize", "aot/thread-api",
     "def main() -> None:\n    q: queue.SimpleQueue[int] = queue.SimpleQueue()\n    print(q.maxsize)\n"),
]


@pytest.mark.parametrize("case", QUEUE_REFUSED, ids=[c[0] for c in QUEUE_REFUSED])
def test_queue_refused(tmp_path: Path, case):
    assert case[1] in refused(tmp_path, "import queue\n\n\n" + case[2])


def test_queue_refused_in_a_library(tmp_path: Path):
    from test_aot_tier_t1a import _write
    from typedpython import aot
    mod = _write(tmp_path, "import queue\n\n\ndef f(x: int) -> int:\n    q: queue.Queue[int] = queue.Queue()\n"
                 "    q.put(x)\n    return q.get()\n", "lib.py")
    with pytest.raises(aot.AotError) as raised:
        aot.generate_library(mod, exports=["f"], prefix="p")
    assert "aot/library-thread" in {f.rule for f in raised.value.findings}
