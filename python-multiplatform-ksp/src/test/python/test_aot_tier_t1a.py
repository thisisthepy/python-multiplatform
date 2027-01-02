"""TypedPython AOT, tier T step 1a (PR-T1a, #443): `threading.Thread` and `threading.Lock` without shared mutable data
(docs/design/typedpython-aot.md 4.4.1 "T1a as built"; agent proposal, not owner-confirmed).

Every program is differential and interleaving-independent: built with the AOT mode and run beside the reference CPython
(the free-threaded 3.15t when that is the interpreter running the tests) on the same arguments, by `threaded_diff()`:
the exit status and standard output are compared exactly (a test whose threads' lines may interleave says so with
`sort_stdout`: the multiset of lines), and standard error as a multiset of lines after the reduction of 4.4.1: the
`Traceback` header and the frame, source and caret lines are dropped, so what is compared is the first line of each
`Exception in thread <name>:` block and the final `Class: message` line (the order of two failing threads' blocks is
itself an interleaving). The sanitizer job runs every program with AddressSanitizer, UBSan and (Linux) LeakSanitizer.

Red before T1a: every program with `import threading` was refused (`aot/import`).
"""
from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from test_aot_tier_s1 import _env, _need_cc, _write
from typedpython import aot
from typedpython.aot import cc as cc_mod

HEAD = "import sys\nimport threading\nimport time\n\n\n"
MAIN = "\n\nif __name__ == \"__main__\":\n    main()\n"


def lf(raw: bytes) -> bytes:
    """Standard output with Windows line ends (a program's text-mode stdout and CPython's both write CRLF there) as LF, for
    a comparison with a literal; two outputs of one platform are compared as they are."""
    return raw.replace(b"\r\n", b"\n")


def reduce_stderr(raw: bytes) -> list[str]:
    """The reduction of 4.4.1: drop the `Traceback` lines and every indented line (frames, source, carets); what remains is
    the `Exception in thread <name>:` lines and the final `Class: message` lines, compared as a multiset."""
    keep = []
    for line in raw.decode("utf-8", "replace").replace("\r\n", "\n").split("\n"):
        if line and not line.startswith(("Traceback", " ", "\t")):
            keep.append(line)
    return sorted(keep)


def _py(src: Path, args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-W", "ignore::SyntaxWarning", str(src), *args], capture_output=True, timeout=60)


def threaded_diff(tmp_path: Path, source: str, argv_cases: list[list[str]] | None = None, *, sort_stdout: bool = False,
                  status: int | None = None, stderr_lines: list[str] | None = None, name: str = "prog.py") -> Path:
    """Build `source` with the AOT mode and compare it with CPython on every argument list: the exit status, standard
    output (exactly, or as sorted lines with `sort_stdout`) and the reduced standard error. `status` and `stderr_lines`
    also pin what CPython did (a guard against a test that compares two empty results)."""
    _need_cc()
    src = _write(tmp_path, HEAD + textwrap.dedent(source).lstrip() + MAIN, name)
    exe = aot.build(src, tmp_path / (src.stem + "_bin"))
    for args in argv_cases or [[]]:
        py = _py(src, args)
        nat = subprocess.run([str(exe), *args], capture_output=True, env=_env(), timeout=60)
        assert nat.returncode == py.returncode, (args, nat.returncode, py.returncode, nat.stderr[-1500:], py.stderr[-1500:])
        if sort_stdout:
            assert sorted(nat.stdout.splitlines()) == sorted(py.stdout.splitlines()), (args, nat.stdout[-2000:], py.stdout[-2000:])
        else:
            assert nat.stdout == py.stdout, (args, nat.stdout[-2500:], py.stdout[-2500:])
        assert reduce_stderr(nat.stderr) == reduce_stderr(py.stderr), (args, nat.stderr[-2500:], py.stderr[-2500:])
        if status is not None:
            assert py.returncode == status, (py.returncode, py.stderr[-1500:])
        if stderr_lines is not None:
            assert reduce_stderr(py.stderr) == sorted(stderr_lines), py.stderr[-1500:]
    return src


def refused(tmp_path: Path, source: str, head: str = HEAD, **kw) -> set[str]:
    src = _write(tmp_path, head + textwrap.dedent(source).lstrip() + MAIN)
    with pytest.raises(aot.AotError) as raised:
        aot.generate(src, **kw)
    return {f.rule for f in raised.value.findings}


# --- start and join --------------------------------------------------------------------------------------------------

def test_start_join_one(tmp_path: Path):
    threaded_diff(tmp_path, """
        def work(k: int, s: str, x: float, ok: bool) -> None:
            print("worker", k, s, x, ok)


        def main() -> None:
            t = threading.Thread(target=work, args=(1, "a", 2.5, True))
            t.start()
            t.join()
            print("done")
    """, status=0)


def test_no_args_and_bare_start(tmp_path: Path):
    threaded_diff(tmp_path, """
        def hello() -> None:
            print("hello")


        def main() -> None:
            t = threading.Thread(target=hello)
            t.start()
            t.join()
            t.join()
            threading.Thread(target=hello).start()
            time.sleep(0.2)
            print("end")
    """, status=0)


def test_return_value_is_discarded(tmp_path: Path):
    threaded_diff(tmp_path, """
        def f(n: int) -> int:
            print("f", n)
            return n * 2


        def g(n: int) -> list[int]:
            return [n, n]


        def main() -> None:
            a = threading.Thread(target=f, args=(21,))
            b = threading.Thread(target=g, args=(3,))
            a.start()
            a.join()
            b.start()
            b.join()
            print("ok")
    """, status=0)


def test_chain_of_threads_forced_by_lock_handoff(tmp_path: Path):
    """A total order from Lock hand-offs: a lock the main thread acquired is released by another thread."""
    threaded_diff(tmp_path, """
        def link(i: int, mine: threading.Lock, nxt: threading.Lock) -> None:
            mine.acquire()
            print("link", i)
            nxt.release()


        def main() -> None:
            l0 = threading.Lock()
            l1 = threading.Lock()
            l2 = threading.Lock()
            l3 = threading.Lock()
            l0.acquire()
            l1.acquire()
            l2.acquire()
            l3.acquire()
            ts: list[threading.Thread] = []
            ts.append(threading.Thread(target=link, args=(2, l2, l3)))
            ts.append(threading.Thread(target=link, args=(1, l1, l2)))
            ts.append(threading.Thread(target=link, args=(0, l0, l1)))
            for t in ts:
                t.start()
            print("started", len(ts))
            l0.release()
            l3.acquire()
            for t in ts:
                t.join()
            print("all done")
    """, status=0)


def test_many_threads_handle_list(tmp_path: Path):
    threaded_diff(tmp_path, """
        def link(i: int, mine: threading.Lock, nxt: threading.Lock) -> None:
            mine.acquire()
            print("link", i)
            nxt.release()


        def main() -> None:
            locks: list[threading.Lock] = []
            for i in range(21):
                lk = threading.Lock()
                lk.acquire()
                locks.append(lk)
            ts: list[threading.Thread] = []
            for i in range(20):
                ts.append(threading.Thread(target=link, args=(i, locks[i], locks[i + 1])))
            for t in ts:
                t.start()
            first = locks[0]
            last = locks[20]
            first.release()
            last.acquire()
            for t in ts:
                t.join()
            print("joined", len(ts))
    """, status=0)


def test_threads_joined_in_a_loop_many_times(tmp_path: Path):
    """500 short threads: the stacks of the finished ones are given back as the program goes (no thread limit is reached)."""
    threaded_diff(tmp_path, """
        def one(i: int) -> None:
            if i % 100 == 0:
                print("one", i)


        def main() -> None:
            for i in range(500):
                t = threading.Thread(target=one, args=(i,))
                t.start()
                t.join()
            print("end")
    """, status=0)


def test_thread_started_by_a_thread(tmp_path: Path):
    """The exit waits for a thread a worker starts while the main thread is already at its end (`threading._shutdown`)."""
    threaded_diff(tmp_path, """
        def inner() -> None:
            time.sleep(0.1)
            print("inner")


        def outer() -> None:
            time.sleep(0.1)
            threading.Thread(target=inner).start()
            print("outer")


        def main() -> None:
            threading.Thread(target=outer).start()
            print("main end")
    """, status=0)


def test_import_forms(tmp_path: Path):
    """`from threading import Thread, Lock`, `import threading as th` and an aliased `Lock`."""
    _need_cc()
    forms = [("import sys\nfrom threading import Thread, Lock\n\n\n", "Thread", "Lock"),
             ("import sys\nimport threading as th\nfrom threading import Lock as L\n\n\n", "th.Thread", "L")]
    for head, thread, lock in forms:
        body = textwrap.dedent("""
            def work(k: int, lk: LOCK) -> None:
                lk.acquire()
                print("worker", k)
                lk.release()


            def main() -> None:
                lk = LOCK()
                t = THREAD(target=work, args=(7, lk))
                t.start()
                t.join()
                u: THREAD = THREAD(target=work, args=(8, lk), name="u")
                u.start()
                u.join()
                print("done", lk.locked())
        """).replace("LOCK", lock).replace("THREAD", thread)
        path = _write(tmp_path, head + body.lstrip() + MAIN, "forms.py")
        exe = aot.build(path, tmp_path / "forms_bin")
        py = _py(path, [])
        nat = subprocess.run([str(exe)], capture_output=True, env=_env(), timeout=60)
        assert (nat.returncode, nat.stdout, reduce_stderr(nat.stderr)) == (py.returncode, py.stdout, reduce_stderr(py.stderr))
        assert lf(py.stdout) == b"worker 7\nworker 8\ndone False\n"


# --- arguments -------------------------------------------------------------------------------------------------------

def test_fresh_allocations_are_transferred(tmp_path: Path):
    threaded_diff(tmp_path, """
        class Acc:
            total: int
            tag: str

            def __init__(self, total: int, tag: str) -> None:
                self.total = total
                self.tag = tag


        def total(xs: list[int], k: int) -> None:
            s = 0
            for x in xs:
                s += x
            print("sum", s, k)


        def words(ws: list[str]) -> None:
            print(" ".join(ws))


        def inst(a: Acc) -> None:
            a.total = a.total + 5
            print(a.tag, a.total)


        def main() -> None:
            n = 5
            a = threading.Thread(target=total, args=([2] * n, 3))
            b = threading.Thread(target=words, args=(["x", "y"],))
            c = threading.Thread(target=inst, args=(Acc(1, "acc"),))
            a.start()
            a.join()
            b.start()
            b.join()
            c.start()
            c.join()
    """, status=0)


def test_str_arguments_are_shared_counted(tmp_path: Path):
    """The same str given to several threads, each of which builds new strs from it: the counts are atomic."""
    threaded_diff(tmp_path, """
        def shout(s: str, k: int) -> None:
            t = s
            for i in range(k):
                t = t + "!"
            print(t)


        def main() -> None:
            base = "hey" + str(len(sys.argv))
            ts: list[threading.Thread] = []
            for k in range(6):
                ts.append(threading.Thread(target=shout, args=(base, k)))
            for t in ts:
                t.start()
                t.join()
    """, status=0)


def test_ten_lock_arguments(tmp_path: Path):
    threaded_diff(tmp_path, """
        def ten(a: threading.Lock, b: threading.Lock, c: threading.Lock, d: threading.Lock, e: threading.Lock,
                f: threading.Lock, g: threading.Lock, h: threading.Lock, i: threading.Lock, j: threading.Lock) -> None:
            a.acquire()
            j.acquire()
            print("held", a.locked(), b.locked(), j.locked())
            a.release()
            j.release()


        def main() -> None:
            ls: list[threading.Lock] = []
            for i in range(10):
                ls.append(threading.Lock())
            second = ls[1]
            second.acquire()
            t = threading.Thread(target=ten, args=(ls[0], ls[1], ls[2], ls[3], ls[4], ls[5], ls[6], ls[7], ls[8], ls[9]))
            t.start()
            t.join()
            z = ls[0]
            print(z.locked(), second.locked())
    """, status=0)


# --- Lock ------------------------------------------------------------------------------------------------------------

def test_lock_acquire_release_locked(tmp_path: Path):
    threaded_diff(tmp_path, """
        def main() -> None:
            lock = threading.Lock()
            print(lock.locked())
            print(lock.acquire())
            print(lock.locked())
            print(lock.acquire(False))
            print(lock.acquire(blocking=False))
            lock.release()
            print(lock.locked())
            print(lock.acquire(True))
            lock.release()
            try:
                lock.release()
            except RuntimeError as e:
                print("RuntimeError", str(e))
            print(lock.acquire(False))
    """, status=0)


def test_lock_released_by_another_thread(tmp_path: Path):
    threaded_diff(tmp_path, """
        def releaser(lk: threading.Lock) -> None:
            print("releasing", lk.locked())
            lk.release()


        def main() -> None:
            lock = threading.Lock()
            lock.acquire()
            t = threading.Thread(target=releaser, args=(lock,))
            t.start()
            lock.acquire()
            print("got it back")
            t.join()
            print(lock.locked())
    """, status=0)


def test_release_unlocked_in_a_thread_is_a_thread_error(tmp_path: Path):
    threaded_diff(tmp_path, """
        def bad(lk: threading.Lock) -> None:
            lk.release()


        def main() -> None:
            lock = threading.Lock()
            t = threading.Thread(target=bad, args=(lock,))
            t.start()
            t.join()
            print("main fine")
    """, status=0, stderr_lines=["Exception in thread Thread-1 (bad):", "RuntimeError: release unlocked lock"])


# --- errors of start and join ----------------------------------------------------------------------------------------

def test_start_twice_and_join_before_start(tmp_path: Path):
    threaded_diff(tmp_path, """
        def f() -> None:
            print("f")


        def main() -> None:
            t = threading.Thread(target=f)
            try:
                t.join()
            except RuntimeError as e:
                print("join:", str(e))
            t.start()
            t.join()
            try:
                t.start()
            except RuntimeError as e:
                print("start:", str(e))
            print("end")
    """, status=0)


# --- exceptions in a thread ------------------------------------------------------------------------------------------

def test_worker_raises_each_builtin_kind_and_a_user_class(tmp_path: Path):
    threaded_diff(tmp_path, """
        class Custom(Exception):
            pass


        class WithCode(ValueError):
            code: int

            def __init__(self, code: int) -> None:
                self.code = code


        def fail(k: int) -> None:
            xs: list[int] = [1, 2]
            d: dict[str, int] = {"a": 1}
            if k == 0:
                print(1 // (k * 0))
            elif k == 1:
                print(xs[k + 9])
            elif k == 2:
                print(d["zz"])
            elif k == 3:
                raise ValueError("bad value")
            elif k == 4:
                raise TypeError("bad type")
            elif k == 5:
                raise RuntimeError("bad run")
            elif k == 6:
                assert k == 99, "assertion text"
            elif k == 7:
                raise OverflowError("too big")
            elif k == 8:
                raise KeyError("kk")
            elif k == 9:
                raise IndexError("ii")
            elif k == 10:
                raise Custom("custom text")
            elif k == 11:
                raise WithCode(7)
            elif k == 12:
                raise Exception("plain")
            elif k == 13:
                raise Custom()


        def main() -> None:
            for k in range(14):
                t = threading.Thread(target=fail, args=(k,))
                t.start()
                t.join()
                print("after", k)
    """, status=0)


def test_a_failing_worker_does_not_stop_the_others(tmp_path: Path):
    threaded_diff(tmp_path, """
        def fine(i: int) -> None:
            print("fine", i)


        def broken(i: int) -> None:
            print("broken", i)
            raise ValueError("boom " + str(i))


        def main() -> None:
            a = threading.Thread(target=fine, args=(1,))
            b = threading.Thread(target=broken, args=(2,))
            c = threading.Thread(target=fine, args=(3,))
            a.start()
            a.join()
            b.start()
            b.join()
            c.start()
            c.join()
            print("exit status is not affected")
    """, status=0, stderr_lines=["Exception in thread Thread-2 (broken):", "ValueError: boom 2"])


def test_worker_exit_is_silent(tmp_path: Path):
    threaded_diff(tmp_path, """
        def quiet(k: int) -> None:
            print("quiet", k)
            if k == 0:
                sys.exit(3)
            if k == 1:
                sys.exit("a message")
            if k == 2:
                raise SystemExit(5)
            if k == 3:
                sys.exit()


        def main() -> None:
            for k in range(4):
                t = threading.Thread(target=quiet, args=(k,))
                t.start()
                t.join()
            print("main continues")
    """, status=0, stderr_lines=[])


def test_thread_names_and_the_counter(tmp_path: Path):
    """`Thread-N (f)`: N counts the unnamed Threads constructed (not started), a named one does not count; `name=` is
    printed as it is."""
    threaded_diff(tmp_path, """
        def f(i: int) -> None:
            raise ValueError("f" + str(i))


        def g() -> None:
            raise KeyError("g")


        def main() -> None:
            a = threading.Thread(target=f, args=(1,))
            b = threading.Thread(target=f, args=(2,), name="worker-b")
            c = threading.Thread(target=g)
            never = threading.Thread(target=g)
            d = threading.Thread(target=g, name="d", daemon=False)
            e = threading.Thread(target=f, args=(5,))
            a.start()
            a.join()
            b.start()
            b.join()
            c.start()
            c.join()
            d.start()
            d.join()
            e.start()
            e.join()
    """, status=0, stderr_lines=[
        "Exception in thread Thread-1 (f):", "ValueError: f1",
        "Exception in thread worker-b:", "ValueError: f2",
        "Exception in thread Thread-2 (g):", "KeyError: 'g'",
        "Exception in thread d:", "KeyError: 'g'",
        "Exception in thread Thread-4 (f):", "ValueError: f5",
    ])


# --- the end of the program ------------------------------------------------------------------------------------------

def test_main_exit_status_waits_for_a_running_thread(tmp_path: Path):
    threaded_diff(tmp_path, """
        def slow() -> None:
            time.sleep(0.3)
            print("slow done")


        def main() -> None:
            threading.Thread(target=slow).start()
            print("main exits")
            sys.exit(3)
    """, status=3)


def test_main_exit_in_a_function_with_a_thread_running(tmp_path: Path):
    threaded_diff(tmp_path, """
        def slow() -> None:
            time.sleep(0.2)
            print("slow done")


        def leave(code: int) -> None:
            sys.exit(code)


        def main() -> None:
            t = threading.Thread(target=slow)
            t.start()
            leave(len(sys.argv) + 6)
    """, argv_cases=[[], ["x"]])


def test_uncaught_main_exception_then_waits(tmp_path: Path):
    threaded_diff(tmp_path, """
        def slow() -> None:
            time.sleep(0.3)
            print("slow done")


        def main() -> None:
            threading.Thread(target=slow).start()
            xs: list[int] = []
            print(xs[1])
    """, status=1, stderr_lines=["IndexError: list index out of range"])


def test_daemon_thread_is_not_waited_for(tmp_path: Path):
    src = threaded_diff(tmp_path, """
        def forever() -> None:
            time.sleep(30)
            print("never printed")


        def main() -> None:
            t = threading.Thread(target=forever, daemon=True)
            t.start()
            print("before")
    """, status=0)
    exe = tmp_path / (src.stem + "_bin")
    t0 = __import__("time").monotonic()
    done = subprocess.run([str(exe)], capture_output=True, env=_env(), timeout=20)
    assert lf(done.stdout) == b"before\n"
    assert __import__("time").monotonic() - t0 < 10        # it did not wait the 30 seconds


@pytest.mark.collector
def test_daemon_false_and_a_cyclic_class_inside_a_worker(tmp_path: Path):
    """A cyclic-capable class used inside a thread: the thread collects its own cycles when it ends (no leak)."""
    threaded_diff(tmp_path, """
        class Node:
            val: int
            peer: "Node | None"

            def __init__(self, val: int) -> None:
                self.val = val
                self.peer = None


        def spin(n: int) -> None:
            total = 0
            for i in range(n):
                a = Node(i)
                b = Node(i + 1)
                a.peer = b
                b.peer = a
                total += a.val + b.val
            print("spun", total)


        def main() -> None:
            t = threading.Thread(target=spin, args=(50,), daemon=False)
            t.start()
            t.join()
            spin(10)
    """, status=0)


# --- standard output -------------------------------------------------------------------------------------------------

def test_a_print_is_never_torn(tmp_path: Path):
    """Four threads print 300 lines each of several pieces at once: the lines may come in any order, but each is whole.
    (CPython writes the pieces of one `print(a, b)` separately, so its own lines can tear: the expected multiset is computed
    here instead of taken from it.)"""
    _need_cc()
    src = _write(tmp_path, HEAD + textwrap.dedent("""
        def spam(who: int, n: int) -> None:
            for i in range(n):
                print("thread", who, "line", i, "of", n, 1.5, True, "end")


        def main() -> None:
            ts: list[threading.Thread] = []
            for w in range(4):
                ts.append(threading.Thread(target=spam, args=(w, 300)))
            for t in ts:
                t.start()
            for t in ts:
                t.join()
    """) + MAIN)
    exe = aot.build(src, tmp_path / "bin")
    for _ in range(5):
        out = subprocess.run([str(exe)], capture_output=True, env=_env(), timeout=60)
        assert out.returncode == 0 and out.stderr == b""
        want = sorted(f"thread {w} line {i} of 300 1.5 True end".encode() for w in range(4) for i in range(300))
        assert sorted(out.stdout.splitlines()) == want


# --- the generated C of a program without a Thread is what it was ---------------------------------------------------

BASELINE: dict[str, str] = {}
PROGRAMS = {
    "ints": """
def fib(n: int) -> int:
    if n < 2:
        return n
    return fib(n - 1) + fib(n - 2)


def main() -> None:
    total = 0
    for i in range(10):
        total += fib(i)
    print(total, 1.5 * total)


if __name__ == "__main__":
    main()
""",
    "uncaught": """
def main() -> None:
    a = [1, 2]
    print(a[5])


if __name__ == "__main__":
    main()
""",
}
# sha256 of the C the AOT mode generated for these programs before T1a (commit ca2288cd), on the benchmark sources and above
# (fannkuch, nbody and spectral_norm: refreshed when narrow versions were added, #443, aot/narrow.py; none has a thread;
# binary_trees and fannkuch again with #443: a temporary instance released after its statement, `%` by an int64 divisor)
PINNED = {
    "ints": "203c5a57421f758f32c4c24e400a776813605ea6e724d9e32ca6f2cab4e3b9d0",
    "uncaught": "944945913016d61ca9dc688e84bcaedf44ce629c13d56e26176f341155c7f7f7",
    "binary_trees": "6473eeec1b46bf3c733a3bce93b63d1257313b1039d0e4317f3b56a30de1f3b6",
    "nbody": "e229ede6ef3140954bef8b5d7839770a170adcf7ad8dad421e3f2322fedbc17d",
    "fannkuch": "86dcecbbd70c5b778e2b1afff56a01352c99fdc31cc0bc33da872b64665ae449",
    "spectral_norm": "e4ead7bb929a6e85dddaad198b4e1cc6f374272a994410a6153c80c2eb5e9fc0",
}


@pytest.mark.parametrize("name", sorted(PINNED))
def test_programs_without_threads_generate_the_same_c(tmp_path: Path, name: str):
    if name in PROGRAMS:
        src = _write(tmp_path, PROGRAMS[name])
    else:
        src = Path(__file__).resolve().parents[4] / "benchmarks" / "typedpython" / "py" / f"{name}.py"
        if not src.is_file():
            pytest.skip("the benchmark sources are not in this checkout")
    text = aot.generate(src)
    assert "tp_aot_thread.h" not in text and "TPA_THREADS" not in text and "tpa_lock" not in text
    assert hashlib.sha256(text.encode()).hexdigest() == PINNED[name]


def test_lock_only_program_does_not_define_threads(tmp_path: Path):
    """A Lock without a Thread links the lock, not the atomic counts or the SystemExit unwinding."""
    src = _write(tmp_path, HEAD + "def main() -> None:\n    lk = threading.Lock()\n    lk.acquire()\n    print(lk.locked())\n" + MAIN)
    text = aot.generate(src)
    assert "tp_aot_thread.h" in text and "TPA_THREADS" not in text


# --- refusals --------------------------------------------------------------------------------------------------------

THREAD_API = [
    # (tier T1e accepts RLock, Condition, Semaphore, BoundedSemaphore and Barrier; test_aot_tier_t1e.py)
    ("timer", "def main() -> None:\n    lk = threading.Timer(1.0, print)\n"),
    ("current_thread", "def main() -> None:\n    t = threading.current_thread()\n"),
    ("from_local", "def main() -> None:\n    pass\n", "from threading import local\n"),
    ("enumerate", "def main() -> None:\n    print(threading.enumerate())\n"),
    ("subclass", "class W(threading.Thread):\n    pass\n\n\ndef main() -> None:\n    pass\n"),
    ("daemon_store", "def f() -> None:\n    pass\n\n\ndef main() -> None:\n    t = threading.Thread(target=f)\n"
                     "    t.daemon = True\n    t.start()\n"),
    ("name_read", "def f() -> None:\n    pass\n\n\ndef main() -> None:\n    t = threading.Thread(target=f)\n    print(t.name)\n"),
    ("is_alive", "def f() -> None:\n    pass\n\n\ndef main() -> None:\n    t = threading.Thread(target=f)\n    t.start()\n"
                 "    print(t.is_alive())\n"),
    ("kwargs", "def f() -> None:\n    pass\n\n\ndef main() -> None:\n    t = threading.Thread(target=f, kwargs={})\n"),
    # (tier T1d accepts `acquire(timeout=t)` and `join(t)`; what stays refused: test_aot_tier_t1d.py)
    ("acquire_timeout_none", "def main() -> None:\n    lk = threading.Lock()\n    lk.acquire(timeout=None)\n"),
    ("join_two", "def f() -> None:\n    pass\n\n\ndef main() -> None:\n    t = threading.Thread(target=f)\n    t.start()\n"
                 "    t.join(1.0, 2.0)\n"),
]


@pytest.mark.parametrize("case", THREAD_API, ids=[c[0] for c in THREAD_API])
def test_refused_thread_api(tmp_path: Path, case):
    extra = case[2] if len(case) > 2 else ""
    assert "aot/thread-api" in refused(tmp_path, case[1], head=HEAD + extra)


THREAD_ARGS = [
    ("lambda", "def main() -> None:\n    t = threading.Thread(target=lambda: None)\n"),
    ("count", "def f(a: int) -> None:\n    pass\n\n\ndef main() -> None:\n    t = threading.Thread(target=f, args=(1, 2))\n"),
    ("missing", "def f(a: int) -> None:\n    pass\n\n\ndef main() -> None:\n    t = threading.Thread(target=f)\n"),
    ("args_not_display", "def f(a: int) -> None:\n    pass\n\n\ndef main() -> None:\n    x = (1,)\n"
                         "    t = threading.Thread(target=f, args=x)\n"),
    ("name_not_const", "def f() -> None:\n    pass\n\n\ndef main() -> None:\n    n = \"w\"\n"
                       "    t = threading.Thread(target=f, name=n)\n"),
    ("daemon_not_const", "def f() -> None:\n    pass\n\n\ndef main() -> None:\n    d = True\n"
                         "    t = threading.Thread(target=f, daemon=d)\n"),
    ("positional", "def f() -> None:\n    pass\n\n\ndef main() -> None:\n    t = threading.Thread(None, f)\n"),
    ("no_target", "def main() -> None:\n    t = threading.Thread(name=\"x\")\n"),
    ("method_target", "class C:\n    v: int\n\n    def __init__(self, v: int) -> None:\n        self.v = v\n\n"
                      "    def m(self) -> None:\n        pass\n\n\ndef main() -> None:\n    c = C(1)\n"
                      "    t = threading.Thread(target=c.m)\n"),
]


@pytest.mark.parametrize("case", THREAD_ARGS, ids=[c[0] for c in THREAD_ARGS])
def test_refused_thread_args(tmp_path: Path, case):
    assert "aot/thread-args" in refused(tmp_path, case[1])


def test_list_of_tuples_crosses_threads(tmp_path: Path):
    """(T1b: a named list, a named instance, a call result and an instance holding a list are shared objects; T1c: dicts,
    sets, lists of instances and lists of tuples too, see test_aot_tier_t1c.py; a class with `__del__` is not compiled at
    all, aot/front-end.) A list of tuples, held as one list per element position, crosses threads under one lock for all
    its element lists (it was `aot/thread-share` before the last T1c step)."""
    src = _write(tmp_path, HEAD + "def f(ps: list[tuple[int, str]]) -> None:\n    ps.append((2, 'b'))\n\n\n"
                 "def main() -> None:\n    ps: list[tuple[int, str]] = [(1, 'a')]\n"
                 "    t = threading.Thread(target=f, args=(ps,))\n    t.start()\n    t.join()\n    print(ps)\n" + MAIN)
    text = aot.generate(src)
    assert "tpa_lock_obj(v_ps__0);" in text


def test_refused_cyclic_class_crossing(tmp_path: Path):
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


def test_a_class_whose_cycle_is_never_closed_crosses(tmp_path: Path):
    """The same class with no call of `link`: the only stores the program makes are of None (#735), so no cycle can exist."""
    threaded_diff(tmp_path, """
        class Node:
            val: int
            peer: "Node | None"

            def __init__(self, val: int) -> None:
                self.val = val
                self.peer = None


        def f(n: Node) -> None:
            print(n.val, n.peer is None)


        def link(a: Node, b: Node) -> None:
            a.peer = b
            b.peer = a


        def main() -> None:
            t = threading.Thread(target=f, args=(Node(1),))
            t.start()
            t.join()
    """)


def test_refused_in_a_library(tmp_path: Path):
    mod = _write(tmp_path, "import threading\n\n\ndef f(x: int) -> int:\n    lk = threading.Lock()\n    return x\n", "lib.py")
    with pytest.raises(aot.AotError) as raised:
        aot.generate_library(mod, exports=["f"], prefix="p")
    assert "aot/library-thread" in {f.rule for f in raised.value.findings}


def test_refused_on_a_target_without_threads(tmp_path: Path):
    src = _write(tmp_path, HEAD + "def f() -> None:\n    pass\n\n\ndef main() -> None:\n"
                 "    threading.Thread(target=f).start()\n" + MAIN)
    with pytest.raises(aot.AotError) as raised:
        aot.generate(src, target="wasm32")
    assert "aot/thread-platform" in {f.rule for f in raised.value.findings}
    aot.generate(src, target="x86_64")            # the same program is fine for a target with threads


def test_with_lock_is_accepted_since_t1b(tmp_path: Path):
    """`with lock:` was `aot/statement` in T1a; T1b lowers it to acquire and `try / finally` release."""
    src = _write(tmp_path, HEAD + "def main() -> None:\n    lk = threading.Lock()\n    with lk:\n        print(1)\n" + MAIN)
    assert "tpa_lock_acquire" in aot.generate(src)


def test_the_exception_header_is_one_flag():
    """Open decision 1: the header line `Exception in thread <name>:` is controlled by one macro in one place."""
    runtime = Path(aot.__file__).resolve().parent.parent / "runtime" / "tp_aot_thread.h"
    text = runtime.read_text(encoding="utf-8")
    assert text.count("TPA_THREAD_EXC_HEADER") >= 3 and text.count('"Exception in thread') == 1


# --- a mutant: join as a no-op must be caught ------------------------------------------------------------------------

def test_mutant_join_as_noop_is_caught(tmp_path: Path, monkeypatch):
    _need_cc()
    source = HEAD + textwrap.dedent("""
        def slow() -> None:
            time.sleep(0.4)
            print("worker finished")


        def main() -> None:
            t = threading.Thread(target=slow)
            t.start()
            t.join()
            print("after join")
    """) + MAIN
    src = _write(tmp_path, source)
    py = _py(src, [])
    assert lf(py.stdout) == b"worker finished\nafter join\n"
    good = aot.build(src, tmp_path / "good")
    assert subprocess.run([str(good)], capture_output=True, env=_env(), timeout=60).stdout == py.stdout
    # the same program against a runtime whose join returns at once
    rt = tmp_path / "rt"
    shutil.copytree(cc_mod.RUNTIME_DIR, rt)
    header = rt / "tp_aot_thread.h"
    text = header.read_text(encoding="utf-8")
    assert "    tpa_mtx_lock(&t->m);\n    while (!t->done) {" in text
    header.write_text(text.replace("    tpa_mtx_lock(&t->m);\n    while (!t->done) {",
                                   "    return 0;\n    tpa_mtx_lock(&t->m);\n    while (!t->done) {"), encoding="utf-8")
    monkeypatch.setattr(cc_mod, "RUNTIME_DIR", rt)
    bad = aot.build(src, tmp_path / "bad")
    out = subprocess.run([str(bad)], capture_output=True, env=_env(), timeout=60).stdout
    assert out != py.stdout and out.startswith(b"after join")        # the output test changed: the mutant is caught


def test_lock_list_compiles_when_the_checker_uses_the_older_typeshed(tmp_path: Path, monkeypatch):
    """The Windows runner's Pyrefly once checked against typeshed before Python 3.13, which spells `threading.Lock`
    `_thread.LockType`: a local bound from a `list[threading.Lock]` element became `obj` (CI 48301377365). The config
    now names the running Python's version, and the older spelling is a lock as well."""
    from typedpython import pyrefly
    assert f'python-version = "{sys.version_info.major}.{sys.version_info.minor}"' in pyrefly._config([])
    real = pyrefly._config
    monkeypatch.setattr(pyrefly, "_config", lambda paths: real(paths).replace(
        f'python-version = "{sys.version_info.major}.{sys.version_info.minor}"', 'python-version = "3.12"'))
    src = _write(tmp_path, HEAD + textwrap.dedent("""
        def main() -> None:
            locks: list[threading.Lock] = []
            for i in range(2):
                locks.append(threading.Lock())
            first = locks[0]
            first.acquire()
            first.release()
            print("ok")
    """).lstrip() + MAIN)
    assert "_tp_Lock" in aot.generate(src)
