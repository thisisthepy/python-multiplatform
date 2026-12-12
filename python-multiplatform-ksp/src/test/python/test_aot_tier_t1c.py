"""TypedPython AOT, tier T step 1c (PR-T1c, #443): shared dicts and sets, the long tail of shared list operations, shared
instances with container fields, shared lists of lists, of tuples and of instances, and `threading.Event`
(docs/design/typedpython-aot.md 4.4.1 "T1c as built"; agent proposal, not owner-confirmed).

Every program is checked against the reference CPython (the free-threaded 3.15t): `threaded_diff` for a result that no
interleaving changes (the threads work on disjoint parts, under a `Lock`, or in an order an `Event` forces), and
`outcome_lines` for a racy program, whose every output line must be in a set of legal lines written from the language
semantics (and checked against CPython samples first, so it is never stricter than CPython). The deadlock rules of the
container locks (L1 to L3) are checked by a lint of the runtime headers.

Red before T1c: a dict or a set reachable from a thread, a list of instances, of dicts or of lists, and every list
operation but an element read and store, `len`, `append`, `pop` and `print` on a shared list were `aot/thread-share`;
`threading.Event` was `aot/thread-api`. A shared list of tuples (one list per element position, all guarded by one
lock) was `aot/thread-share` until the last T1c step.
"""
from __future__ import annotations

import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from test_aot_tier_s1 import _env, _need_cc, _write
from test_aot_tier_t1a import HEAD, MAIN, refused, threaded_diff
from test_aot_tier_t1b import shared_report
from typedpython import aot


def outcome_lines(tmp_path: Path, source: str, legal, *, runs: int = 8, must: set[str] | None = None) -> None:
    """Every stdout line of every run (CPython first, then the AOT build `runs` times) satisfies `legal(line)`; the
    status is 0. `must`: lines that some AOT or CPython run must have printed (a forced interleaving)."""
    _need_cc()
    src = _write(tmp_path, HEAD + textwrap.dedent(source).lstrip() + MAIN)
    seen: set[str] = set()
    for _ in range(3):
        py = subprocess.run([sys.executable, "-W", "ignore::SyntaxWarning", str(src)], capture_output=True, timeout=60)
        assert py.returncode == 0, py.stderr[-1500:]
        for line in py.stdout.decode().splitlines():
            assert legal(line), ("the predicate is stricter than CPython", line)
            seen.add(line)
    exe = aot.build(src, tmp_path / (src.stem + "_bin"))
    for _ in range(runs):
        nat = subprocess.run([str(exe)], capture_output=True, env=_env(), timeout=60)
        assert nat.returncode == 0, nat.stderr[-1500:]
        for line in nat.stdout.decode().splitlines():
            assert legal(line), (line, nat.stdout[-800:])
            seen.add(line)
    for m in must or ():
        assert m in seen, (m, seen)


# --- Event ----------------------------------------------------------------------------------------------------------

def test_event_handshake_orders_two_threads(tmp_path: Path):
    """An Event-ordered handshake: each side waits for the other's `set`, so the output order is forced."""
    threaded_diff(tmp_path, """
        def worker(ping: threading.Event, pong: threading.Event, k: int) -> None:
            for i in range(k):
                ping.wait()
                ping.clear()
                print("pong", i)
                pong.set()


        def main() -> None:
            ping = threading.Event()
            pong = threading.Event()
            print(ping.is_set(), pong.is_set())
            t = threading.Thread(target=worker, args=(ping, pong, 4))
            t.start()
            for i in range(4):
                print("ping", i)
                ping.set()
                got = pong.wait()
                pong.clear()
                print("back", i, got)
            t.join()
            print(ping.is_set(), pong.is_set())
    """, status=0)


def test_event_from_import_field_and_slot(tmp_path: Path):
    threaded_diff(tmp_path, """
        from threading import Event

        ready = Event()


        class Gate:
            ev: Event
            n: int

            def __init__(self) -> None:
                self.ev = Event()
                self.n = 0


        def opener(g: Gate) -> None:
            g.n = 7
            ev = g.ev                   # (a method of a field is called through a name in the AOT mode)
            ev.set()
            ready.set()


        def main() -> None:
            g = Gate()
            t = threading.Thread(target=opener, args=(g,))
            t.start()
            ev = g.ev
            ev.wait()
            ready.wait()
            print(g.n, ev.is_set(), ready.is_set())
            t.join()
            ev.clear()
            print(ev.is_set())
    """, status=0)


def test_event_many_waiters(tmp_path: Path):
    """`set` wakes every waiter; a waiter that comes after `set` returns at once."""
    threaded_diff(tmp_path, """
        def waiter(go: threading.Event, out: list[int], i: int) -> None:
            go.wait()
            out[i] = i + 1


        def main() -> None:
            go = threading.Event()
            out: list[int] = [0] * 6
            ts: list[threading.Thread] = []
            for i in range(6):
                t = threading.Thread(target=waiter, args=(go, out, i))
                ts.append(t)
                t.start()
            print(out)
            go.set()
            for t in ts:
                t.join()
            print(out, go.wait())
    """, status=0)


def test_event_report_is_r3(tmp_path: Path):
    text = shared_report(tmp_path, """
        def f(e: threading.Event) -> None:
            e.set()


        def main() -> None:
            e = threading.Event()
            t = threading.Thread(target=f, args=(e,))
            t.start()
            e.wait()
            t.join()
    """)
    assert any("Event" in x and "R3" in x for x in text.splitlines()), text


@pytest.mark.parametrize("call", ["e.wait(1.0, 2.0)", "e.wait(time=0.5)"])
def test_event_wait_with_other_arguments_is_refused(tmp_path: Path, call: str):
    """(`wait(timeout)` is accepted since tier T1d, test_aot_tier_t1d.py.)"""
    assert "aot/thread-api" in refused(tmp_path, f"""
        def main() -> None:
            e = threading.Event()
            {call}
    """)


def test_event_in_a_library_is_refused(tmp_path: Path):
    mod = _write(tmp_path, "import threading\n\n\ndef f(x: int) -> int:\n    e = threading.Event()\n    return x\n", "lib.py")
    with pytest.raises(aot.AotError) as raised:
        aot.generate_library(mod, exports=["f"], prefix="p")
    assert "aot/library-thread" in {f.rule for f in raised.value.findings}


# --- shared dict ----------------------------------------------------------------------------------------------------

def test_dict_disjoint_keys_from_many_threads(tmp_path: Path):
    """`d[k] = v` is atomic on a shared dict: no entry is lost however the stores interleave (also through resizes)."""
    threaded_diff(tmp_path, """
        def fill(d: dict[int, int], k: int) -> None:
            for j in range(400):
                d[k * 1000 + j] = j


        def main() -> None:
            d: dict[int, int] = {}
            ts: list[threading.Thread] = []
            for k in range(4):
                t = threading.Thread(target=fill, args=(d, k))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            total = 0
            for v in d.values():
                total += v
            print(len(d), total, 3017 in d, 5000 in d)
    """, status=0)


def test_dict_counter_under_a_lock(tmp_path: Path):
    threaded_diff(tmp_path, """
        def count(d: dict[str, int], lock: threading.Lock, words: list[str]) -> None:
            for _ in range(200):
                for w in words:
                    with lock:
                        d[w] = d.get(w, 0) + 1


        def main() -> None:
            d: dict[str, int] = {}
            lock = threading.Lock()
            words: list[str] = ["a", "bb", "a", "ccc"]
            ts: list[threading.Thread] = []
            for _ in range(3):
                t = threading.Thread(target=count, args=(d, lock, words))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            print(d)
    """, status=0)


def test_dict_operations_in_a_worker(tmp_path: Path):
    """Every dict operation of the provided API on a dict another thread holds: get, pop, setdefault, update, copy, del,
    `in`, ==, clear, the views and their loops."""
    threaded_diff(tmp_path, """
        def work(d: dict[str, int], other: dict[str, int], out: list[int]) -> None:
            d["x"] = 1
            d["y"] = 2
            d.setdefault("z", 3)
            out.append(d.pop("y"))
            out.append(d.pop("q", -1))
            out.append(d.get("x", 0) + d.get("nope", 10))
            d.update(other)
            if "w" in d:
                out.append(d["w"])
            del d["x"]
            c = d.copy()
            out.append(len(c))
            out.append(1 if c == d else 0)
            for k, v in d.items():
                out.append(len(k) * 100 + v)
            for k in d:
                out.append(len(k))
            for v in d.values():
                out.append(v)
            d.clear()
            out.append(len(d))


        def main() -> None:
            d: dict[str, int] = {"start": 9}
            other: dict[str, int] = {"w": 40, "v": 50}
            out: list[int] = []
            t = threading.Thread(target=work, args=(d, other, out))
            t.start()
            t.join()
            print(out, d, other)
    """, status=0)


def test_dict_of_dicts(tmp_path: Path):
    threaded_diff(tmp_path, """
        def work(d: dict[str, dict[int, int]], k: int) -> None:
            inner: dict[int, int] = {k: k * k}
            d["t" + str(k)] = inner


        def main() -> None:
            d: dict[str, dict[int, int]] = {}
            ts: list[threading.Thread] = []
            for k in range(3):
                t = threading.Thread(target=work, args=(d, k))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            keys: list[str] = []
            for name in d:
                keys.append(name)
            keys.sort()
            for name in keys:
                print(name, d[name])
            print(len(d))
    """, status=0)


def test_dict_iteration_against_a_mutating_thread(tmp_path: Path):
    """A loop over a dict that another thread grows ends normally or with one of CPython's RuntimeErrors (3.15t gives "keys
    changed" too when the size it sees matches), never anything else."""
    outcome_lines(tmp_path, """
        def grow(d: dict[int, int], go: threading.Event) -> None:
            go.wait()
            for j in range(2000):
                d[100 + j] = j


        def walk(d: dict[int, int], go: threading.Event) -> None:
            n = 0
            go.set()
            try:
                for _ in range(50):
                    for k in d:
                        n += 1
                print("done")
            except RuntimeError as e:
                print("err", e)


        def main() -> None:
            d: dict[int, int] = {}
            for i in range(50):
                d[i] = i
            go = threading.Event()
            a = threading.Thread(target=grow, args=(d, go))
            b = threading.Thread(target=walk, args=(d, go))
            a.start()
            b.start()
            a.join()
            b.join()
            print("len", len(d))
    """, lambda line: line in ("done", "err dictionary changed size during iteration",
                               "err dictionary keys changed during iteration", "len 2050"))


def test_dict_racy_read_modify_write_is_bounded(tmp_path: Path):
    """`d[k] += 1` without a lock is a read and a write: updates may be lost, never invented. A thread can store a value
    read before another thread's whole run, so the total can fall far below one thread's 1000 (seen locally: 495, and
    in CI 48728141886 on Windows); the least total of 4 x 1000 such updates is 2, the same bound as t1b's list test."""
    outcome_lines(tmp_path, """
        def bump(d: dict[str, int]) -> None:
            for _ in range(1000):
                d["n"] += 1


        def main() -> None:
            d: dict[str, int] = {"n": 0}
            ts: list[threading.Thread] = []
            for _ in range(4):
                t = threading.Thread(target=bump, args=(d,))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            print(d["n"])
    """, lambda line: 2 <= int(line) <= 4000)


# --- shared set -----------------------------------------------------------------------------------------------------

def test_set_add_discard_from_threads(tmp_path: Path):
    threaded_diff(tmp_path, """
        def add(s: set[int], k: int) -> None:
            for j in range(300):
                s.add(k * 1000 + j)
            for j in range(0, 300, 2):
                s.discard(k * 1000 + j)


        def main() -> None:
            s: set[int] = set()
            ts: list[threading.Thread] = []
            for k in range(4):
                t = threading.Thread(target=add, args=(s, k))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            total = 0
            for v in range(4000):           # (a loop over a set is aot/set-order in every AOT program)
                if v in s:
                    total += v
            print(len(s), total, 1001 in s, 1002 in s)
    """, status=0)


def test_set_operations_in_a_worker(tmp_path: Path):
    threaded_diff(tmp_path, """
        def work(a: set[str], b: set[str], out: list[int]) -> None:
            a.add("x")
            a.remove("p")
            u = a | b
            i = a & b
            d = a - b
            x = a ^ b
            out.append(len(u))
            out.append(len(i))
            out.append(len(d))
            out.append(len(x))
            out.append(1 if a <= u else 0)
            out.append(1 if "x" in a else 0)
            out.append(1 if a == b else 0)
            a.clear()
            out.append(len(a))


        def main() -> None:
            a: set[str] = {"p", "q", "r"}
            b: set[str] = {"q", "s"}
            out: list[int] = []
            t = threading.Thread(target=work, args=(a, b, out))
            t.start()
            t.join()
            print(out, len(b))
    """, status=0)


def test_set_operation_against_a_mutating_thread_sees_one_state(tmp_path: Path):
    """`s | e` while another thread adds to `s` reads `s` under its lock: the result is one state of `s` (the first m adds,
    for some m), never a torn one. (A loop over a set is aot/set-order in every AOT program, so a set has no iterator
    whose "Set changed size during iteration" could show here.)"""
    outcome_lines(tmp_path, """
        def grow(s: set[int], go: threading.Event) -> None:
            go.wait()
            for j in range(3000):
                s.add(100 + j)


        def snap(s: set[int], go: threading.Event) -> None:
            e: set[int] = set()
            bad = 0
            go.set()
            for _ in range(40):
                u = s | e
                m = len(u) - 50
                if m < 0 or (100 + m) in u or (m > 0 and (99 + m) not in u) or 49 not in u:
                    bad += 1
            print("bad", bad)


        def main() -> None:
            s: set[int] = set()
            for i in range(50):
                s.add(i)
            go = threading.Event()
            a = threading.Thread(target=grow, args=(s, go))
            b = threading.Thread(target=snap, args=(s, go))
            a.start()
            b.start()
            a.join()
            b.join()
            print("len", len(s))
    """, lambda line: line in ("bad 0", "len 3050"))


# --- the long tail of a shared list ------------------------------------------------------------------------------------

def test_list_long_tail_under_a_lock(tmp_path: Path):
    """insert, extend, +=, clear, sort, sorted, reverse, remove, del, slices, index / count / in, +, *, == and < on lists
    two threads hold, each step under a Lock (the result is fixed)."""
    threaded_diff(tmp_path, """
        def work(xs: list[int], ys: list[int], lock: threading.Lock, out: list[int]) -> None:
            with lock:
                xs.insert(0, 9)
                xs.extend(ys)
                xs += ys
                xs.sort()
                out.append(xs.index(9))
                out.append(xs.count(2))
                out.append(1 if 7 in xs else 0)
                xs.reverse()
                xs.remove(2)
                del xs[0]
                zs = xs[1:4]
                out.append(len(zs))
                xs[0:2] = ys
                ws = xs + ys
                vs = ys * 3
                out.append(len(ws) + len(vs))
                out.append(1 if xs == ys else 0)
                out.append(1 if ys < xs else 0)
                ss = sorted(xs)
                out.append(ss[0])
                del xs[1:3]
                out.append(len(xs))


        def main() -> None:
            xs: list[int] = [5, 3, 1]
            ys: list[int] = [2, 4]
            lock = threading.Lock()
            out: list[int] = []
            ts: list[threading.Thread] = []
            for _ in range(2):
                t = threading.Thread(target=work, args=(xs, ys, lock, out))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            print(xs, ys, out)
            xs.clear()
            print(xs)
    """, status=0)


def test_str_and_float_lists_long_tail(tmp_path: Path):
    threaded_diff(tmp_path, """
        def work(names: list[str], xs: list[float], lock: threading.Lock, k: int) -> None:
            with lock:
                names.insert(0, "n" + str(k))
                names.sort()
                names.reverse()
                xs.insert(0, k * 1.5)
                xs.sort()
                xs.reverse()
                if "zz" in names:
                    names.remove("zz")


        def main() -> None:
            names: list[str] = ["zz", "b", "a"]
            xs: list[float] = [0.5]
            lock = threading.Lock()
            ts: list[threading.Thread] = []
            for k in range(3):
                t = threading.Thread(target=work, args=(names, xs, lock, k))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            names.sort()
            xs.sort()
            print(names, xs, sorted(names, reverse=True))
    """, status=0)


def test_sort_of_a_shared_list_against_appends(tmp_path: Path):
    """A sort holds the list's lock for the whole sort: an append lands before or after it, never inside it. The
    list ends with every element, and a sorted run of the first ones."""
    outcome_lines(tmp_path, """
        def sorter(xs: list[int]) -> None:
            for _ in range(30):
                xs.sort()


        def adder(xs: list[int]) -> None:
            for j in range(3000):
                xs.append(3000 - j)


        def main() -> None:
            xs: list[int] = [7, 3, 5]
            a = threading.Thread(target=sorter, args=(xs,))
            b = threading.Thread(target=adder, args=(xs,))
            a.start()
            b.start()
            a.join()
            b.join()
            total = 0
            for v in xs:
                total += v
            print(len(xs), total)
    """, lambda line: line == "3003 " + str(sum(range(1, 3001)) + 15))


def test_for_loop_over_a_growing_shared_list(tmp_path: Path):
    """The step of a `for` reads the index and the length under the list's lock, as CPython's list iterator: a loop
    over a list another thread pops from never raises IndexError."""
    outcome_lines(tmp_path, """
        def popper(xs: list[int]) -> None:
            for _ in range(1500):
                if len(xs) > 0:
                    xs.pop()


        def walker(xs: list[int]) -> None:
            seen = 0
            for _ in range(20):
                for v in xs:
                    seen += 1
            print("walked", seen >= 0)


        def main() -> None:
            xs: list[int] = list(range(2000))
            a = threading.Thread(target=popper, args=(xs,))
            b = threading.Thread(target=walker, args=(xs,))
            a.start()
            b.start()
            a.join()
            b.join()
            print(len(xs) == 500)
    """, lambda line: line in ("walked True", "True"))


# --- shared instances with container fields, shared lists of lists, tuples, instances ---------------------------------

def test_instance_with_dict_and_list_fields(tmp_path: Path):
    threaded_diff(tmp_path, """
        class Item:
            v: int

            def __init__(self, v: int) -> None:
                self.v = v


        class Store:
            index: dict[str, int]
            items: list[Item]
            names: list[str]
            lock: threading.Lock

            def __init__(self) -> None:
                self.index = {}
                self.items = []
                self.names = []
                self.lock = threading.Lock()


        def work(s: Store, k: int) -> None:
            for j in range(50):
                key = "k" + str(k) + "-" + str(j)
                with s.lock:
                    s.index[key] = j
                    s.items.append(Item(j))
                    s.names.append(key)


        def main() -> None:
            s = Store()
            ts: list[threading.Thread] = []
            for k in range(3):
                t = threading.Thread(target=work, args=(s, k))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            total = 0
            for it in s.items:
                total += it.v
            print(len(s.index), len(s.items), len(s.names), total)
    """, status=0)


def test_shared_list_of_instances(tmp_path: Path):
    threaded_diff(tmp_path, """
        class P:
            x: int

            def __init__(self, x: int) -> None:
                self.x = x


        def work(ps: list[P], k: int) -> None:
            for j in range(100):
                ps.append(P(k * 1000 + j))
            p = ps[0]
            if p.x < 0:
                print("never")


        def main() -> None:
            ps: list[P] = [P(0)]
            ts: list[threading.Thread] = []
            for k in range(3):
                t = threading.Thread(target=work, args=(ps, k))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            total = 0
            for p in ps:
                total += p.x
            print(len(ps), total)
    """, status=0)


def test_shared_list_of_lists(tmp_path: Path):
    threaded_diff(tmp_path, """
        def work(rows: list[list[int]], k: int) -> None:
            for j in range(40):
                row: list[int] = [k, j]
                rows.append(row)
            r = rows[0]
            r.append(k)


        def main() -> None:
            first: list[int] = [0]
            rows: list[list[int]] = [first]
            ts: list[threading.Thread] = []
            for k in range(3):
                t = threading.Thread(target=work, args=(rows, k))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            total = 0
            for row in rows:
                total += len(row)
            print(len(rows), total, sorted(first))
    """, status=0)


def _whole_tuples(line: str) -> bool:
    """A printed list of tuples (k, 2k, 'k'): every item whole (no element of one tuple beside an element of another)."""
    import ast as _ast
    try:
        items = _ast.literal_eval(line)
    except (ValueError, SyntaxError):
        return False
    return isinstance(items, list) and all(isinstance(t, tuple) and len(t) == 3 and t[1] == 2 * t[0] and t[2] == str(t[0])
                                           for t in items)


def test_shared_list_of_tuples_appended_from_many_threads(tmp_path: Path):
    """A list of tuples is held as one list per element position; every operation on a shared one takes one lock that
    guards all its element lists, so a tuple is appended whole (T1c, a shared list of tuples)."""
    threaded_diff(tmp_path, """
        def work(ps: list[tuple[int, int, str]], k: int) -> None:
            for j in range(60):
                v = k * 1000 + j
                ps.append((v, v * 2, str(v)))


        def main() -> None:
            ps: list[tuple[int, int, str]] = []
            ts: list[threading.Thread] = []
            for k in range(4):
                t = threading.Thread(target=work, args=(ps, k))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            ps.sort()
            total = 0
            good = True
            for a, b, c in ps:
                total += a
                if b != a * 2 or c != str(a):
                    good = False
            print(len(ps), total, good, ps[0], ps[-1])
    """, status=0)


def test_shared_list_of_tuples_operations_in_a_worker(tmp_path: Path):
    """Every list-of-tuples operation on a list another thread holds: append, insert, pop, store, read, unpack, `in`,
    count, index, remove, sort, reverse, del, slices, extend, `+=`, `+`, `==`, `<`, len, print, str, a loop, an element of
    an item, clear (the main thread waits, so the result is fixed)."""
    threaded_diff(tmp_path, """
        def work(ps: list[tuple[int, str]], qs: list[tuple[int, str]], out: list[str]) -> None:
            ps.append((5, "e"))
            ps.insert(0, (9, "i"))
            x = ps.pop()
            y = ps.pop(0)
            ps[1] = (x[0] + y[0], y[1] + x[1])
            a, b = ps[0]
            t = ps[2]
            out.append(str(a) + b + str(t[0]) + t[1])
            found = (1, "a") in ps
            c = ps.count((2, "b"))
            at = ps.index((3, "c"))
            out.append(str(found) + " " + str(c) + " " + str(at))
            ps.remove((3, "c"))
            ps.sort()
            text = str(ps)
            out.append(text)
            ps.sort(reverse=True)
            ps.reverse()
            del ps[0]
            q = ps[1:3]
            ps.extend(q)
            ps += [(7, "g")]
            r = ps + qs
            same = r == ps
            less = qs < ps
            out.append(str(len(r)) + " " + str(same) + " " + str(less) + " " + ps[1][1])
            print(ps, len(ps))
            print(f"{ps[0]} and {ps}")
            n = 0
            for k, s in ps:
                n += k + len(s)
            out.append(str(n))
            del ps[1:3]
            qs.clear()


        def main() -> None:
            ps: list[tuple[int, str]] = [(1, "a"), (2, "b"), (3, "c"), (4, "d")]
            qs: list[tuple[int, str]] = [(0, "z")]
            out: list[str] = []
            t = threading.Thread(target=work, args=(ps, qs, out))
            t.start()
            t.join()
            print(out)
            print(ps, qs)
    """, status=0)


def test_shared_list_of_tuples_read_while_appended_is_whole(tmp_path: Path):
    """A reader iterating, indexing and printing a list of tuples another thread appends to sees only whole tuples: the
    `for` step reads the length and every element under the one lock, a read of `ps[i]` reads all its elements at once,
    and the repr is built under the lock."""
    outcome_lines(tmp_path, """
        def adder(ps: list[tuple[int, int, str]]) -> None:
            for j in range(3000):
                ps.append((j, j * 2, str(j)))


        def reader(ps: list[tuple[int, int, str]]) -> None:
            bad = 0
            for i in range(40):
                for a, b, c in ps:
                    if b != a * 2 or c != str(a):
                        bad += 1
                n = len(ps)
                if n > 0:
                    t = ps[n - 1]
                    if t[1] != t[0] * 2 or t[2] != str(t[0]):
                        bad += 1
                    k = n // 2
                    want = (k, k * 2, str(k))
                    if ps[k] != want:
                        bad += 1
                if i == 20:
                    print(ps)
            print("bad", bad)


        def main() -> None:
            ps: list[tuple[int, int, str]] = []
            a = threading.Thread(target=adder, args=(ps,))
            b = threading.Thread(target=reader, args=(ps,))
            a.start()
            b.start()
            a.join()
            b.join()
            print("len", len(ps))
    """, lambda line: line in ("bad 0", "len 3000") or _whole_tuples(line))


def test_shared_list_of_tuples_loop_against_pops(tmp_path: Path):
    """A `for` over a list of tuples another thread pops from ends as CPython's list iterator does, never with an
    IndexError, and every item it sees is whole."""
    outcome_lines(tmp_path, """
        def popper(ps: list[tuple[int, str]]) -> None:
            for _ in range(1500):
                try:
                    ps.pop()
                except IndexError:
                    pass


        def walker(ps: list[tuple[int, str]]) -> None:
            bad = 0
            for _ in range(20):
                for v, s in ps:
                    if str(v) != s:
                        bad += 1
            print("walked", bad)


        def main() -> None:
            ps: list[tuple[int, str]] = []
            for i in range(2000):
                ps.append((i, str(i)))
            a = threading.Thread(target=popper, args=(ps,))
            b = threading.Thread(target=walker, args=(ps,))
            a.start()
            b.start()
            a.join()
            b.join()
            print(len(ps) == 500, ps[-1])
    """, lambda line: line in ("walked 0", "True (499, '499')"))


def test_shared_instance_with_a_list_of_tuples_field(tmp_path: Path):
    """A list of tuples field of a shared instance is one field per element position: binding it (`xs = s.ps`) and
    storing it (`s.ps = ys`) take the instance's lock for all of them, so a reader never pairs the elements of one list
    with those of another."""
    outcome_lines(tmp_path, """
        class Store:
            ps: list[tuple[int, str]]

            def __init__(self) -> None:
                start: list[tuple[int, str]] = []
                self.ps = start


        def swapper(s: Store) -> None:
            ones: list[tuple[int, str]] = [(1, "1"), (1, "1")]
            twos: list[tuple[int, str]] = [(2, "2"), (2, "2"), (2, "2")]
            for j in range(3000):
                if j % 2 == 0:
                    s.ps = ones
                else:
                    s.ps = twos


        def reader(s: Store) -> None:
            bad = 0
            for _ in range(3000):
                xs = s.ps
                for v, w in xs:
                    if str(v) != w:
                        bad += 1
            print("bad", bad)


        def main() -> None:
            s = Store()
            a = threading.Thread(target=swapper, args=(s,))
            b = threading.Thread(target=reader, args=(s,))
            a.start()
            b.start()
            a.join()
            b.join()
            xs = s.ps
            print("len", len(xs))
    """, lambda line: line in ("bad 0", "len 3"))


def test_shared_list_of_tuples_is_one_shared_site(tmp_path: Path):
    """The escape analysis answers for the list of tuples as one site: its element lists are shared when the list is,
    so a list of tuples that stays in one thread of a threaded program takes no lock."""
    report = shared_report(tmp_path, """
        def work(ps: list[tuple[int, str]], k: int) -> None:
            ps.append((k, "w"))


        def main() -> None:
            ps: list[tuple[int, str]] = []
            t = threading.Thread(target=work, args=(ps, 1))
            t.start()
            t.join()
            print(len(ps))
    """)
    assert re.search(r"main:\d+ ps = list -> heap-rc \(shared\)", report), report
    src = _write(tmp_path, HEAD + textwrap.dedent('''
        def work(k: int) -> None:
            ps: list[tuple[int, str]] = []
            ps.append((k, "w"))
            ps.insert(0, (k + 1, "v"))
            print(ps, len(ps))


        def main() -> None:
            t = threading.Thread(target=work, args=(5,))
            t.start()
            t.join()
    ''').lstrip() + MAIN, "local.py")
    text = aot.generate(src)
    assert "v_ps__0" in text
    assert not re.search(r"tpa_(lock_obj2?|hold_io2?|s_\w+)\([^)]*v_ps__", text), "a local list of tuples took a lock"



def test_local_list_of_tuples_in_a_threaded_program(tmp_path: Path):
    threaded_diff(tmp_path, """
        def work(k: int) -> None:
            ps: list[tuple[int, str]] = []
            for j in range(3):
                ps.append((k + j, "w"))
            total = 0
            for a, b in ps:
                total += a + len(b)
            print(total)


        def main() -> None:
            t = threading.Thread(target=work, args=(5,))
            t.start()
            t.join()
    """, status=0)


def test_shared_list_of_dicts(tmp_path: Path):
    threaded_diff(tmp_path, """
        def work(ds: list[dict[str, int]], k: int) -> None:
            d: dict[str, int] = {"k": k}
            ds.append(d)
            first = ds[0]
            first["seen"] = 1


        def main() -> None:
            ds: list[dict[str, int]] = [{"k": -1}]
            ts: list[threading.Thread] = []
            for k in range(3):
                t = threading.Thread(target=work, args=(ds, k))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            total = 0
            for d in ds:
                total += d["k"]
            print(len(ds), total, ds[0])
    """, status=0)


# --- what stays refused -----------------------------------------------------------------------------------------------

# --- the lint of the deadlock rules L1 to L3 ---------------------------------------------------------------------------

_RUNTIME = Path(aot.__file__).resolve().parent.parent / "runtime"
_LOCK = re.compile(r"\b(tpa_lock_obj2?|tpa_int_list__lock|tpa_str_list__lock2?|TPA_STR_LIST__LOCK2?|tpa_dict__lock2?|"
                   r"tpa_hold_io2?)\(")
_UNLOCK = re.compile(r"\b(tpa_unlock_obj2?|tpa_int_list__unlock|tpa_str_list__unlock2?|TPA_STR_LIST__UNLOCK2?|"
                     r"tpa_dict__unlock2?|tpa_unhold_io2?)\(")
# what a held container lock never runs: program code (a `tpf_` function), a program Lock or Event, a thread wait, a block
# on a condition, a sleep (L1); the release of a counted value that may reach zero (L2: freeing runs destructors); a call
# through a function pointer that is not one of the runtime's own retain or compare helpers (L3). Tier T1d adds the timed
# waits and the queue monitor (`tpa_qmon_*`), which are blocking calls too.
_FORBIDDEN = re.compile(r"\btpf_|\btpa_lock_acquire(_ns|_timed)?\(|\btpa_event_wait(_timed)?\(|\btpa_thread_join(_timed)?\(|"
                        r"\btpa_mtx_lock\(|\btpa_cnd_wait(_until)?\(|\bpthread_cond_(timed)?wait(_relative_np)?\(|"
                        r"\bSleepConditionVariableSRW\(|\btpa_qmon_|\bpthread_join\(|\bnanosleep\(|\bSleep\(|"
                        r"\busleep\(|_release\(|\bfree\(")


def _lock_regions(text: str) -> list[tuple[int, str]]:
    """(line, text) of every span from a container lock to the next unlock, inside one function body."""
    out: list[tuple[int, str]] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        code = line.split("//")[0]
        if _LOCK.search(code) and not code.lstrip().startswith(("static", "#", "*", "/*")) and "while" not in code:
            j, body = i, []
            while j < len(lines) and not _UNLOCK.search(lines[j].split("//")[0]):
                body.append(lines[j])
                j += 1
            out.append((i + 1, "\n".join(body[1:] if _LOCK.search(body[0]) else body)))
            i = j
        i += 1
    return out


def test_lint_container_locks_are_leaves():
    """L1 to L3 (4.4.1): between a container lock and its unlock, the runtime runs no program code, takes no program Lock,
    waits on nothing, releases no counted value and frees nothing (the old values go after the unlock)."""
    bad: list[str] = []
    count = 0
    for name in ("tp_aot.h", "tp_aot_int.h", "tp_aot_str.h", "tp_aot_dict.h", "tp_aot_thread.h"):
        text = (_RUNTIME / name).read_text(encoding="utf-8")
        for line, body in _lock_regions(text):
            count += 1
            for m in _FORBIDDEN.finditer(body):
                bad.append(f"{name}:{line}: `{m.group(0)}` under a container lock")
    assert count >= 10, count                     # the lint sees the regions (a lint that finds nothing checks nothing)
    assert not bad, "\n".join(bad)


def test_lint_two_locks_are_taken_in_order():
    """L1: a second container lock is taken only by the two-lock helpers, which order the two by address (or stripe)."""
    text = (_RUNTIME / "tp_aot.h").read_text(encoding="utf-8")
    assert "tpa_lock_obj2" in text and "tpa_hold_io2" in text
    for helper in ("tpa_lock_obj2", "tpa_hold_io2"):
        body = text[text.index(f"static inline void {helper}("):]
        body = body[:body.index("\n}\n")]
        assert "<" in body, helper                # an order is chosen


def test_lint_the_generated_helpers(tmp_path: Path):
    """The emitter's locked helpers of a program obey the same rules (no program code, no release under the lock)."""
    src = _write(tmp_path, HEAD + textwrap.dedent("""
        def work(xs: list[int], d: dict[str, int], s: set[int], names: list[str]) -> None:
            xs.append(1)
            xs.insert(0, 2)
            xs.sort()
            d["a"] = 1
            s.add(3)
            names.append("x")
            names.sort()


        def main() -> None:
            xs: list[int] = [1]
            d: dict[str, int] = {}
            s: set[int] = set()
            names: list[str] = []
            t = threading.Thread(target=work, args=(xs, d, s, names))
            t.start()
            t.join()
            print(xs, d, len(s), names)
    """) + MAIN)
    text = aot.generate(src)
    regions = _lock_regions(text)
    assert len(regions) >= 5, len(regions)
    for line, body in regions:
        assert not re.search(r"\btpf_|tpa_lock_acquire\(|tpa_event_wait\(|tpa_thread_join\(", body), (line, body)


def test_lint_list_of_tuples_regions(tmp_path: Path):
    """The one lock of a shared list of tuples obeys L1 to L3: between it and its unlock the program runs no program code,
    prints nothing and takes no other container lock."""
    src = _write(tmp_path, HEAD + textwrap.dedent("""
        def work(ps: list[tuple[int, str]], qs: list[tuple[int, str]]) -> None:
            ps.append((1, "a"))
            ps.insert(0, (2, "b"))
            x = ps.pop()
            ps[0] = x
            a, b = ps[0]
            ps.sort()
            ps.extend(qs)
            found = (1, "a") in ps
            for k, s in ps:
                print(k, s, a, b, found)
            print(ps, qs == ps)


        def main() -> None:
            ps: list[tuple[int, str]] = [(3, "c")]
            qs: list[tuple[int, str]] = [(4, "d")]
            t = threading.Thread(target=work, args=(ps, qs))
            t.start()
            t.join()
    """) + MAIN)
    text = aot.generate(src)
    regions = [(line, body) for line, body in _lock_regions(text) if "v_ps__0" in text.splitlines()[line - 1]]
    assert len(regions) >= 8, len(regions)
    for line, body in regions:
        assert not re.search(r"\btpf_|tpa_lock_acquire\(|tpa_event_wait\(|tpa_thread_join\(|tpa_print|fwrite\(|"
                             r"tpa_lock_obj2?\(|tpa_hold_io", body), (line, body)


# --- programs without threads ----------------------------------------------------------------------------------------

def test_programs_without_threads_have_no_container_locks(tmp_path: Path):
    src = _write(tmp_path, textwrap.dedent("""
        def main() -> None:
            d: dict[str, int] = {"a": 1}
            s: set[int] = {1, 2}
            xs: list[int] = [3, 1, 2]
            xs.sort()
            xs.insert(0, 5)
            print(d, len(s), xs)
    """) + MAIN)
    text = aot.generate(src)
    assert "TPA_SHARED" not in text and "tpa_hold_io" not in text and "tpa_lock_obj" not in text


MINGW = "x86_64-w64-mingw32-gcc"


@pytest.mark.skipif(__import__("shutil").which(MINGW) is None, reason="needs the MinGW-w64 cross compiler")
def test_threaded_c_compiles_for_windows_with_mingw(tmp_path: Path):
    """The Windows branches of the thread runtime (SRW locks, `_beginthreadex`, the stripe and list lock yields, which call
    `SwitchToThread` there: MinGW and clang on Windows have no `sched_yield`) compile against the Windows headers. The CI's
    Windows job builds with MSVC; this catches a POSIX call left in a `_WIN32` path on any machine with the cross compiler.
    Tier T1d: the timed waits (`SleepConditionVariableSRW` with the remaining milliseconds) and the queue monitor too."""
    from typedpython.aot import cc as cc_mod
    src = _write(tmp_path, HEAD + "import queue\n\n\n" + textwrap.dedent('''
        def work(xs: list[int], d: dict[str, int], ps: list[tuple[int, str]], lk: threading.Lock, ev: threading.Event,
                 q: queue.Queue[int]) -> None:
            ev.wait()
            print(ev.wait(0.5), lk.acquire(True, 0.5))
            lk.release()
            for i in range(10):
                with lk:
                    xs.append(i)
                    d[str(i)] = i
                ps.append((i, str(i)))
                q.put(i, timeout=1.0)
            xs.sort()


        def main() -> None:
            xs: list[int] = []
            d: dict[str, int] = {}
            ps: list[tuple[int, str]] = []
            lk = threading.Lock()
            ev = threading.Event()
            q: queue.Queue[int] = queue.Queue(4)
            sq: queue.SimpleQueue[str] = queue.SimpleQueue()
            pq: queue.PriorityQueue[int] = queue.PriorityQueue()
            t = threading.Thread(target=work, args=(xs, d, ps, lk, ev, q))
            t.start()
            ev.set()
            for _ in range(10):
                pq.put(q.get(timeout=5.0))
            sq.put("x")
            t.join(5.0)
            print(len(xs), len(d), len(ps), pq.get(), sq.get(True, 1.0))
    ''').lstrip() + MAIN)
    c_file = tmp_path / "w.c"
    c_file.write_text(aot.generate(src), encoding="utf-8")
    r = subprocess.run([MINGW, "-std=c11", "-fsyntax-only", "-Wno-unknown-pragmas", "-Werror=implicit-function-declaration",
                        f"-I{cc_mod.RUNTIME_DIR}", str(c_file)], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr[-3000:]
