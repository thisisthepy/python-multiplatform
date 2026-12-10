"""TypedPython AOT, tier T step 1c: invariant stress of shared dicts, sets, the long tail of shared lists, lists of
containers, container fields and Event (agent proposal, not owner-confirmed).

Every program runs many threads on shared objects and checks an invariant that holds in EVERY interleaving (each dict and
set operation is linearizable: no entry lost or invented, a length never torn, an iteration against a mutating thread
ends or raises CPython's RuntimeError and nothing else). Run with TP_SANITIZE=1 (AddressSanitizer and UBSan: a use after
free of an entry, an element or a field value ends the program) and with TP_SANITIZE=thread (ThreadSanitizer: a data
race is a report and a non-zero status). The shared runner is `run_ok` of the T1b stress file.
"""
from __future__ import annotations

from pathlib import Path

from test_aot_threads_stress_t1b import run_ok


def test_dict_store_pop_len_linearizable(tmp_path: Path):
    run_ok(tmp_path, """
        def churn(d: dict[int, int], k: int, bad: list[int]) -> None:
            for j in range(3000):
                d[k * 100000 + j] = j
                if j % 3 == 0:
                    v = d.pop(k * 100000 + j)
                    if v != j:
                        bad[0] = bad[0] + 1
                n = len(d)
                if n < 0:
                    bad[0] = bad[0] + 1


        def main() -> None:
            d: dict[int, int] = {}
            bad: list[int] = [0]
            ts: list[threading.Thread] = []
            for k in range(4):
                t = threading.Thread(target=churn, args=(d, k, bad))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            print(len(d), bad[0])
    """, b"8000 0\n")


def test_dict_str_values_replaced_and_read(tmp_path: Path):
    """A str value replaced by one thread while another reads it: the reader always gets a whole string (the old one is
    released after the store, never under a reader)."""
    run_ok(tmp_path, """
        def writer(d: dict[str, str], k: int) -> None:
            for i in range(3000):
                d["slot"] = "w" + str(k) + "-" + str(i)
                d["k" + str(i % 50)] = "v" + str(i)


        def reader(d: dict[str, str], bad: list[int]) -> None:
            for _ in range(3000):
                s = d.get("slot", "w-")
                if len(s) < 2 or s[0] != "w":
                    bad[0] = bad[0] + 1
                if "k3" in d:
                    x = d.get("k3", "v")
                    if x[0] != "v":
                        bad[0] = bad[0] + 1


        def main() -> None:
            d: dict[str, str] = {"slot": "w0-0"}
            bad: list[int] = [0]
            ts: list[threading.Thread] = []
            for k in range(3):
                t = threading.Thread(target=writer, args=(d, k))
                ts.append(t)
                t.start()
            for _ in range(3):
                t = threading.Thread(target=reader, args=(d, bad))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            print(len(d), bad[0])
    """, b"51 0\n")


def test_dict_iteration_only_raises_cpythons_error(tmp_path: Path):
    run_ok(tmp_path, """
        def grow(d: dict[int, int]) -> None:
            for j in range(4000):
                d[1000 + j] = j
                if j % 2 == 0:
                    d.pop(1000 + j, 0)


        def walk(d: dict[int, int], errs: list[int]) -> None:
            for _ in range(200):
                try:
                    for k, v in d.items():
                        if k < 0 or v < 0:
                            errs[1] = errs[1] + 1
                except RuntimeError as e:
                    m = str(e)
                    if m != "dictionary changed size during iteration" and m != "dictionary keys changed during iteration":
                        errs[1] = errs[1] + 1


        def main() -> None:
            d: dict[int, int] = {}
            for i in range(100):
                d[i] = i
            errs: list[int] = [0, 0]
            ts: list[threading.Thread] = []
            for _ in range(2):
                t = threading.Thread(target=grow, args=(d,))
                ts.append(t)
                t.start()
            for _ in range(2):
                t = threading.Thread(target=walk, args=(d, errs))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            print(len(d), errs[1])
    """, b"2100 0\n")


def test_set_add_discard_conserve(tmp_path: Path):
    run_ok(tmp_path, """
        def churn(s: set[int], k: int) -> None:
            for j in range(3000):
                s.add(k * 100000 + j)
                if j % 2 == 1:
                    s.discard(k * 100000 + j)


        def walk(s: set[int], errs: list[int]) -> None:
            e: set[int] = set()
            for _ in range(200):
                u = s | e                   # (one state of s: every churn thread holds at most one odd item)
                if len(u) > 6004 or (len(u) > 0 and 0 not in u and 100000 not in u and 200000 not in u
                                     and 300000 not in u):
                    errs[0] = errs[0] + 1


        def main() -> None:
            s: set[int] = set()
            errs: list[int] = [0]
            ts: list[threading.Thread] = []
            for k in range(4):
                t = threading.Thread(target=churn, args=(s, k))
                ts.append(t)
                t.start()
            w = threading.Thread(target=walk, args=(s, errs))
            ts.append(w)
            w.start()
            for t in ts:
                t.join()
            print(len(s), errs[0])
    """, b"6000 0\n")


def test_list_insert_remove_sort_reverse_conserve(tmp_path: Path):
    run_ok(tmp_path, """
        def churn(xs: list[int], k: int) -> None:
            for j in range(800):
                xs.insert(0, k)
                xs.insert(len(xs) // 2, k)
                if j % 4 == 0:
                    xs.sort()
                if j % 5 == 0:
                    xs.reverse()
                xs.remove(k)


        def reader(xs: list[int], bad: list[int]) -> None:
            for _ in range(300):
                for v in xs:
                    if v < 0 or v > 3:
                        bad[0] = bad[0] + 1
                ys = xs[:]
                if len(ys) < 0:
                    bad[0] = bad[0] + 1
                c = xs.count(1)
                if c < 0:
                    bad[0] = bad[0] + 1


        def main() -> None:
            xs: list[int] = []
            bad: list[int] = [0]
            ts: list[threading.Thread] = []
            for k in range(4):
                t = threading.Thread(target=churn, args=(xs, k))
                ts.append(t)
                t.start()
            r = threading.Thread(target=reader, args=(xs, bad))
            ts.append(r)
            r.start()
            for t in ts:
                t.join()
            print(len(xs), xs.count(0), xs.count(3), bad[0])
    """, b"3200 800 800 0\n")


def test_str_list_sort_against_stores(tmp_path: Path):
    """Sorting a list of str holds its lock for the whole sort: a concurrent append waits, so none is lost (the
    copy-sort-write-back of a pin would lose one) and no str is freed twice (the sanitizer runs check that)."""
    run_ok(tmp_path, """
        def sorter(xs: list[str]) -> None:
            for _ in range(200):
                xs.sort()
                xs.reverse()


        def storer(xs: list[str], k: int) -> None:
            for j in range(2000):
                xs.append("s" + str(k) + "-" + str(j))
                xs[0] = "a" + str(j)


        def main() -> None:
            xs: list[str] = ["m", "b", "x"]
            ts: list[threading.Thread] = []
            t = threading.Thread(target=sorter, args=(xs,))
            ts.append(t)
            t.start()
            for k in range(3):
                t = threading.Thread(target=storer, args=(xs, k))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            bad = 0
            for s in xs:                # (a store may replace an appended str the sort moved to the front)
                if s[0] not in "abmsx":
                    bad += 1
            print(len(xs), bad == 0)
    """, b"6003 True\n")


def test_list_of_lists_and_dict_fields_churn(tmp_path: Path):
    run_ok(tmp_path, """
        class Hub:
            rows: list[list[int]]
            index: dict[str, int]

            def __init__(self) -> None:
                self.rows = []
                self.index = {}


        def churn(h: Hub, k: int, bad: list[int]) -> None:
            rows = h.rows
            for j in range(1000):
                row: list[int] = [k, j]
                rows.append(row)
                h.index["k" + str(k)] = j
                if len(rows) > 10:
                    r = rows.pop()
                    if len(r) != 2:
                        bad[0] = bad[0] + 1
                v = h.index.get("k" + str(k), -1)
                if v < -1:
                    bad[0] = bad[0] + 1
                if j % 100 == 0:
                    old: dict[str, int] = {}
                    h.index = old


        def main() -> None:
            h = Hub()
            bad: list[int] = [0]
            ts: list[threading.Thread] = []
            for k in range(4):
                t = threading.Thread(target=churn, args=(h, k, bad))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            print(len(h.rows) >= 4 and len(h.rows) <= 14, bad[0])
    """, b"True 0\n")


def test_event_ping_pong_many_rounds(tmp_path: Path):
    run_ok(tmp_path, """
        def side(mine: threading.Event, other: threading.Event, c: list[int], k: int) -> None:
            for _ in range(300):
                mine.wait()
                mine.clear()
                c[k] = c[k] + 1
                other.set()


        def main() -> None:
            a = threading.Event()
            b = threading.Event()
            c: list[int] = [0, 0]
            t1 = threading.Thread(target=side, args=(a, b, c, 0))
            t2 = threading.Thread(target=side, args=(b, a, c, 1))
            t1.start()
            t2.start()
            a.set()
            t1.join()
            t2.join()
            print(c)
    """, b"[300, 300]\n")


def test_list_of_tuples_appends_pops_against_readers(tmp_path: Path):
    """A shared list of tuples is one list per element position under one lock: appends, inserts, pops and a sort race
    readers that iterate, index and print it, and every tuple any of them sees is whole (k, 2k, str(k)); nothing is lost
    (the length plus the pops is every append)."""
    run_ok(tmp_path, """
        def adder(ps: list[tuple[int, int, str]], k: int) -> None:
            for j in range(2000):
                v = k * 10000 + j
                ps.append((v, v * 2, str(v)))
                if j % 7 == 0:
                    ps.insert(0, (v, v * 2, str(v)))


        def popper(ps: list[tuple[int, int, str]], k: int, popped: list[int], bad: list[int]) -> None:
            n = 0
            for j in range(1500):
                try:
                    a, b, c = ps.pop()
                    n += 1
                    if b != a * 2 or c != str(a):
                        bad[k] = bad[k] + 1
                except IndexError:
                    pass
                if j % 500 == 0:
                    ps.sort()
            popped[k] = n


        def reader(ps: list[tuple[int, int, str]], k: int, bad: list[int]) -> None:
            for i in range(60):
                for a, b, c in ps:
                    if b != a * 2 or c != str(a):
                        bad[k] = bad[k] + 1
                n = len(ps)
                if n > 0:
                    try:
                        t = ps[n // 2]
                        if t[1] != t[0] * 2 or t[2] != str(t[0]):
                            bad[k] = bad[k] + 1
                    except IndexError:
                        pass
                s = str(ps)
                if s[0] != "[" or s[len(s) - 1] != "]":
                    bad[k] = bad[k] + 1


        def main() -> None:
            ps: list[tuple[int, int, str]] = []
            popped: list[int] = [0, 0]
            bad: list[int] = [0, 0, 0, 0]
            ts: list[threading.Thread] = []
            for k in range(3):
                t = threading.Thread(target=adder, args=(ps, k))
                ts.append(t)
                t.start()
            for k in range(2):
                t = threading.Thread(target=popper, args=(ps, k, popped, bad))
                ts.append(t)
                t.start()
            for k in range(2, 4):
                t = threading.Thread(target=reader, args=(ps, k, bad))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            whole = 0
            for a, b, c in ps:
                if b == a * 2 and c == str(a):
                    whole += 1
            print(len(ps) + popped[0] + popped[1], whole == len(ps), bad[0] + bad[1] + bad[2] + bad[3])
    """, b"6858 True 0\n")
