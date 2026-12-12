"""TypedPython AOT, tier T step 1e: invariant stress of `RLock`, `Condition`, `Semaphore`, `BoundedSemaphore` and `Barrier`
(agent proposal, not owner-confirmed).

Every program runs many threads and checks an invariant that holds in EVERY interleaving (an outcome-set predicate, not one
output of one schedule): a counter under a re-entered RLock loses no increment, a Condition-guarded buffer never goes
over its capacity nor loses an item, a semaphore never lets more threads in than its value, a barrier over many
generations lets nobody pass early, and a `notify_all` storm wakes every waiter. Run with TP_SANITIZE=1 (AddressSanitizer
and UBSan) and with TP_SANITIZE=thread (ThreadSanitizer: a data race is a report and a non-zero status). The shared runner is
`run_ok` of the T1b stress file.
"""
from __future__ import annotations

from pathlib import Path

from test_aot_threads_stress_t1b import run_ok


def test_rlock_counter_with_reentry_loses_nothing(tmp_path: Path):
    run_ok(tmp_path, """
        def bump(r: threading.RLock, out: list[int], n: int) -> None:
            for i in range(n):
                with r:
                    with r:
                        r.acquire()
                        out[0] += 1
                        r.release()


        def main() -> None:
            r = threading.RLock()
            out: list[int] = [0]
            ts: list[threading.Thread] = []
            for k in range(6):
                ts.append(threading.Thread(target=bump, args=(r, out, 3000)))
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            print(out[0], r.locked())
    """, b"18000 False\n")


def test_condition_bounded_buffer_never_over_capacity_nor_loses_an_item(tmp_path: Path):
    run_ok(tmp_path, """
        class Buf:
            n: int
            cap: int
            high: int
            eaten: int
            made: int

            def __init__(self, cap: int) -> None:
                self.n = 0
                self.cap = cap
                self.high = 0
                self.eaten = 0
                self.made = 0


        def producer(c: threading.Condition, b: Buf, base: int, count: int) -> None:
            for i in range(count):
                with c:
                    while b.n >= b.cap:
                        c.wait()
                    b.n = b.n + 1
                    b.made = b.made + 1
                    if b.n > b.high:
                        b.high = b.n
                    c.notify_all()


        def consumer(c: threading.Condition, b: Buf, count: int) -> None:
            for i in range(count):
                with c:
                    while b.n == 0:
                        c.wait()
                    b.n = b.n - 1
                    b.eaten = b.eaten + 1
                    c.notify_all()


        def main() -> None:
            c = threading.Condition()
            b = Buf(5)
            ts: list[threading.Thread] = []
            for k in range(3):
                ts.append(threading.Thread(target=producer, args=(c, b, k, 1500)))
            for k in range(3):
                ts.append(threading.Thread(target=consumer, args=(c, b, 1500)))
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            print(b.n, b.eaten, b.made, b.high <= 5)
    """, b"0 4500 4500 True\n")


def test_condition_timed_waits_and_notifies_race_without_loss(tmp_path: Path):
    """Waiters with a short timeout race notifiers: every wake-up either was a notify or a timeout, the lock is held on
    return in both cases, and the number of notified waits never exceeds the notifies."""
    run_ok(tmp_path, """
        def waiter(c: threading.Condition, out: list[int], n: int) -> None:
            for i in range(n):
                with c:
                    if c.wait(0.0005):
                        out[0] += 1
                    else:
                        out[1] += 1


        def notifier(c: threading.Condition, out: list[int], n: int) -> None:
            for i in range(n):
                with c:
                    c.notify()
                    out[2] += 1


        def main() -> None:
            c = threading.Condition()
            out: list[int] = [0, 0, 0]
            ts: list[threading.Thread] = []
            for k in range(4):
                ts.append(threading.Thread(target=waiter, args=(c, out, 300)))
            for k in range(2):
                ts.append(threading.Thread(target=notifier, args=(c, out, 600)))
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            print(out[0] + out[1], out[0] <= out[2], c.locked())
    """, b"1200 True False\n")


def test_semaphore_pool_never_lets_more_than_its_value_in(tmp_path: Path):
    run_ok(tmp_path, """
        def worker(s: threading.Semaphore, lk: threading.Lock, st: list[int], n: int) -> None:
            for i in range(n):
                s.acquire()
                with lk:
                    st[0] += 1
                    if st[0] > st[1]:
                        st[1] = st[0]
                    st[2] += 1
                with lk:
                    st[0] -= 1
                s.release()


        def timed(s: threading.BoundedSemaphore, st: list[int], n: int) -> None:
            for i in range(n):
                if s.acquire(True, 0.001):
                    st[3] += 1
                    s.release()


        def main() -> None:
            s = threading.Semaphore(3)
            lk = threading.Lock()
            st: list[int] = [0, 0, 0, 0]
            b = threading.BoundedSemaphore(1)
            ts: list[threading.Thread] = []
            for k in range(8):
                ts.append(threading.Thread(target=worker, args=(s, lk, st, 1500)))
            for k in range(2):
                ts.append(threading.Thread(target=timed, args=(b, st, 500)))
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            print(st[0], st[1] <= 3, st[2], st[3] <= 1000, s.acquire(False), s.acquire(False), s.acquire(False), s.acquire(False))
    """, b"0 True 12000 True True True True False\n")


def test_barrier_over_many_generations_lets_nobody_pass_early(tmp_path: Path):
    run_ok(tmp_path, """
        def party(b: threading.Barrier, lk: threading.Lock, arrived: list[int], bad: list[int], parties: int, rounds: int) -> None:
            for r in range(rounds):
                with lk:
                    arrived[r] += 1
                b.wait()
                with lk:
                    if arrived[r] != parties:
                        bad[0] += 1


        def main() -> None:
            b = threading.Barrier(5)
            lk = threading.Lock()
            arrived: list[int] = [0] * 400
            bad: list[int] = [0]
            ts: list[threading.Thread] = []
            for k in range(5):
                ts.append(threading.Thread(target=party, args=(b, lk, arrived, bad, 5, 400)))
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            print(bad[0], b.n_waiting, b.broken)
    """, b"0 0 False\n")


def test_notify_all_storm_wakes_every_waiter(tmp_path: Path):
    run_ok(tmp_path, """
        class Phase:
            go: int
            woke: int

            def __init__(self) -> None:
                self.go = 0
                self.woke = 0


        def waiter(c: threading.Condition, p: Phase, rounds: int) -> None:
            for r in range(rounds):
                with c:
                    while p.go <= r:
                        c.wait()
                    p.woke = p.woke + 1


        def main() -> None:
            c = threading.Condition()
            p = Phase()
            ts: list[threading.Thread] = []
            for k in range(8):
                ts.append(threading.Thread(target=waiter, args=(c, p, 200)))
            for t in ts:
                t.start()
            for r in range(200):
                with c:
                    p.go = p.go + 1
                    c.notify_all()
                time.sleep(0.0001)
            for t in ts:
                t.join()
            print(p.woke, p.go)
    """, b"1600 200\n")
