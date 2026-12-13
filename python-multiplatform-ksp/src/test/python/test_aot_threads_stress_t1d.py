"""TypedPython AOT, tier T step 1d: invariant stress of the queue monitor and the timed waits (agent proposal, not
owner-confirmed).

Every program runs many threads on shared queues and checks an invariant that holds in EVERY interleaving: each item put
is got exactly once (the sum and the count of what the consumers got equal what the producers put), a bounded queue never
holds more than its `maxsize`, `join` returns only after every `task_done`, and a timed wait that races a notify ends
either way without losing the item. Run with TP_SANITIZE=1 (AddressSanitizer and UBSan) and with TP_SANITIZE=thread
(ThreadSanitizer: a data race is a report and a non-zero status). The shared runner is `run_ok` of the T1b stress file.
"""
from __future__ import annotations

from pathlib import Path

from test_aot_threads_stress_t1b import run_ok


def test_many_producers_many_consumers_each_item_once(tmp_path: Path):
    run_ok(tmp_path, """
        import queue


        def producer(q: queue.Queue[int], base: int, n: int) -> None:
            for i in range(n):
                q.put(base + i)


        def consumer(q: queue.Queue[int], out: list[int], lk: threading.Lock) -> None:
            total = 0
            count = 0
            while True:
                x = q.get()
                if x < 0:
                    break
                total += x
                count += 1
            with lk:
                out[0] += total
                out[1] += count


        def main() -> None:
            q: queue.Queue[int] = queue.Queue(8)
            out: list[int] = [0, 0]
            lk = threading.Lock()
            ps: list[threading.Thread] = []
            cs: list[threading.Thread] = []
            for k in range(4):
                ps.append(threading.Thread(target=producer, args=(q, k * 10000, 2000)))
            for k in range(3):
                cs.append(threading.Thread(target=consumer, args=(q, out, lk)))
            for t in ps:
                t.start()
            for t in cs:
                t.start()
            for t in ps:
                t.join()
            for k in range(3):
                q.put(-1)
            for t in cs:
                t.join()
            print(out[0], out[1], q.qsize())
    """, b"127996000 8000 0\n")


def test_bounded_queue_churn_never_over_maxsize(tmp_path: Path):
    """Strings through a bounded LIFO and a bounded priority queue with timed puts and gets: no item lost or doubled, the
    size never above `maxsize`, the strings intact (their references move through the queue's list)."""
    run_ok(tmp_path, """
        import queue


        def churn(q: queue.LifoQueue[str], pq: queue.PriorityQueue[int], k: int, out: list[int], lk: threading.Lock) -> None:
            got = 0
            bad = 0
            for i in range(1500):
                while True:
                    try:
                        q.put("s" + str(k) + "-" + str(i), timeout=0.001)
                        break
                    except queue.Full:
                        pass
                if q.qsize() > 4:
                    bad += 1
                pq.put(i % 7)
                try:
                    s = q.get(timeout=0.001)
                    if s[0] != "s":
                        bad += 1
                    got += 1
                except queue.Empty:
                    pass
                pq.get()
            with lk:
                out[0] += got
                out[1] += bad


        def main() -> None:
            q: queue.LifoQueue[str] = queue.LifoQueue(4)
            pq: queue.PriorityQueue[int] = queue.PriorityQueue()
            out: list[int] = [0, 0]
            lk = threading.Lock()
            ts: list[threading.Thread] = []
            for k in range(4):
                ts.append(threading.Thread(target=churn, args=(q, pq, k, out, lk)))
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            print(out[0] + q.qsize(), out[1], pq.qsize())
    """, b"6000 0 0\n")


def test_task_done_join_and_shutdown_race(tmp_path: Path):
    """Workers call `task_done` while the main thread joins; then an immediate shutdown wakes every blocked getter with
    ShutDown (none stays blocked)."""
    run_ok(tmp_path, """
        import queue


        def worker(q: queue.Queue[int], out: list[int], lk: threading.Lock) -> None:
            n = 0
            while True:
                try:
                    x = q.get()
                except queue.ShutDown:
                    break
                n += x
                q.task_done()
            with lk:
                out[0] += n
                out[1] += 1


        def main() -> None:
            q: queue.Queue[int] = queue.Queue()
            out: list[int] = [0, 0]
            lk = threading.Lock()
            ts: list[threading.Thread] = []
            for k in range(4):
                ts.append(threading.Thread(target=worker, args=(q, out, lk)))
            for t in ts:
                t.start()
            for i in range(4000):
                q.put(1)
            q.join()
            q.shutdown(immediate=True)
            for t in ts:
                t.join()
            print(out[0], out[1])
    """, b"4000 4\n")


def test_simple_queue_and_timed_event_handoff(tmp_path: Path):
    """A SimpleQueue between threads with timed gets, and timed Event and Lock waits racing their set and release."""
    run_ok(tmp_path, """
        import queue


        def feeder(sq: queue.SimpleQueue[int], ev: threading.Event, lk: threading.Lock) -> None:
            for i in range(3000):
                sq.put(i)
                if i % 100 == 0:
                    ev.set()
                    ev.clear()
                    lk.acquire()
                    lk.release()
            sq.put(-1)


        def main() -> None:
            sq: queue.SimpleQueue[int] = queue.SimpleQueue()
            ev = threading.Event()
            lk = threading.Lock()
            th = threading.Thread(target=feeder, args=(sq, ev, lk))
            th.start()
            total = 0
            count = 0
            while True:
                try:
                    x = sq.get(True, 0.001)
                except queue.Empty:
                    ev.wait(0.0005)
                    if lk.acquire(True, 0.0005):
                        lk.release()
                    continue
                if x < 0:
                    break
                total += x
                count += 1
            th.join(30.0)
            print(total, count)
    """, b"4498500 3000\n")


def test_shared_set_items_bytes_optional_str_and_float_tuples(tmp_path: Path):
    """#443 T1d: one set put many times into a queue is got by three consumers at once, each adding to it (the set is
    shared, its in-object lock guards every `add` and `len`); bytes through a PriorityQueue, `str | None` through a LIFO
    and float tuples through a PriorityQueue under churn. Every value added is in the set at the end; no item is lost."""
    run_ok(tmp_path, """
        import queue


        def consumer(q: queue.Queue[set[int]], bq: queue.PriorityQueue[bytes], oq: queue.LifoQueue[str | None],
                     tq: queue.PriorityQueue[tuple[float, str]], k: int, out: list[int], lk: threading.Lock) -> None:
            n = 0
            bad = 0
            while True:
                s = q.get()
                if len(s) == 0:
                    break
                s.add(k * 100000 + n)
                n += 1
                if n % 2 == 0:
                    bq.put(b"ab")
                else:
                    bq.put(b"a")
                b = bq.get()
                if len(b) == 0:
                    bad += 1
                oq.put(None if n % 3 == 0 else "s")
                o = oq.get()
                if o is not None and o != "s":
                    bad += 1
                tq.put((float(n % 5) * 0.5, "t"))
                f, t = tq.get()
                if f < 0.0 or t != "t":
                    bad += 1
            with lk:
                out[0] += n
                out[1] += bad


        def main() -> None:
            q: queue.Queue[set[int]] = queue.Queue(16)
            bq: queue.PriorityQueue[bytes] = queue.PriorityQueue()
            oq: queue.LifoQueue[str | None] = queue.LifoQueue()
            tq: queue.PriorityQueue[tuple[float, str]] = queue.PriorityQueue()
            shared: set[int] = {-1}
            out: list[int] = [0, 0]
            lk = threading.Lock()
            cs: list[threading.Thread] = []
            for k in range(3):
                cs.append(threading.Thread(target=consumer, args=(q, bq, oq, tq, k, out, lk)))
            for t in cs:
                t.start()
            for i in range(3000):
                q.put(shared)
            for k in range(3):
                stop: set[int] = set()
                q.put(stop)
            for t in cs:
                t.join()
            print(len(shared), out[0], out[1], bq.qsize(), oq.qsize(), tq.qsize())
    """, b"3001 3000 0 0 0 0\n")
