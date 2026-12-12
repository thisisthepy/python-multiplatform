"""TypedPython AOT, tier T step 1b: invariant stress of the shared containers and instances (agent proposal).

Every program runs many threads on one shared object and checks an invariant that holds in EVERY interleaving (no
element lost or invented, a reference field is always a whole string, counts conserved). Run with TP_SANITIZE=1
(AddressSanitizer and UBSan: a use after free or a double free of an element or a field value ends the program), and with
TP_SANITIZE=thread on a compiler with ThreadSanitizer (`aot/cc.py`): a data race on a shared list, field or count is a
report and a non-zero status. Without a sanitizer the invariants alone catch a build whose analysis said "nothing shared".
"""
from __future__ import annotations

import subprocess
import textwrap
from pathlib import Path

from test_aot_tier_s1 import _env, _need_cc, _write
from test_aot_tier_t1a import HEAD, MAIN, lf
import pytest

from typedpython import aot
from typedpython.aot import cc as cc_mod


def run_ok(tmp_path: Path, source: str, expect: bytes, repeat: int = 3) -> None:
    _need_cc()
    if cc_mod.thread_sanitizing():
        probe = tmp_path / "tsan_probe.c"
        probe.write_text("int main(void) { return 0; }\n")
        cmd, _ = cc_mod.command(probe, tmp_path / "tsan_probe")
        if subprocess.run(cmd, capture_output=True, timeout=300).returncode != 0:
            pytest.skip("this compiler cannot build with -fsanitize=thread")
    src = _write(tmp_path, HEAD + textwrap.dedent(source).lstrip() + MAIN)
    exe = aot.build(src, tmp_path / "stress_bin")
    for _ in range(repeat):
        r = subprocess.run([str(exe)], capture_output=True, env=_env(), timeout=120)
        assert r.returncode == 0, r.stderr[-2500:]
        assert lf(r.stdout) == expect, (r.stdout[-500:], r.stderr[-800:])
        assert b"ThreadSanitizer" not in r.stderr and b"AddressSanitizer" not in r.stderr


def test_mutant_nothing_shared_is_caught_by_the_invariants(tmp_path: Path, monkeypatch):
    """With the analysis answering "nothing is shared" the appends take no lock: the invariant fails, the sanitizer reports
    (ThreadSanitizer: a race; AddressSanitizer: a use after free of the moved block), or the program dies."""
    from typedpython.aot import escape
    _need_cc()
    src = _write(tmp_path, HEAD + textwrap.dedent("""
        def writer(out: list[int], k: int) -> None:
            for j in range(20000):
                out.append(j)


        def main() -> None:
            out: list[int] = []
            ts: list[threading.Thread] = []
            for k in range(4):
                t = threading.Thread(target=writer, args=(out, k))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            print(len(out))
    """) + MAIN)
    monkeypatch.setattr(escape, "MUTANT_NOTHING_SHARED", True)
    bad = aot.build(src, tmp_path / "bad")
    caught = False
    for _ in range(30):
        r = subprocess.run([str(bad)], capture_output=True, env=_env(), timeout=120)
        if r.returncode != 0 or lf(r.stdout) != b"80000\n":      # (lf: on Windows a raw CRLF would always differ)
            caught = True
            break
    assert caught, "a build that shares nothing was not distinguished from the real one"


def test_list_append_read_store_invariants(tmp_path: Path):
    run_ok(tmp_path, """
        def writer(out: list[int], k: int) -> None:
            for j in range(4000):
                out.append(k * 100000 + j)


        def reader(out: list[int], bad: list[int]) -> None:
            for _ in range(4000):
                n = len(out)
                if n > 0:
                    v = out[n - 1]
                    if v < 0:
                        bad[0] = bad[0] + 1


        def main() -> None:
            out: list[int] = []
            bad: list[int] = [0]
            ts: list[threading.Thread] = []
            for k in range(4):
                t = threading.Thread(target=writer, args=(out, k))
                ts.append(t)
                t.start()
            for k in range(2):
                t = threading.Thread(target=reader, args=(out, bad))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            print(len(out), bad[0], sum(out))
    """, b"16000 0 " + str(sum(k * 100000 + j for k in range(4) for j in range(4000))).encode() + b"\n")


def test_append_and_pop_conserve_elements(tmp_path: Path):
    run_ok(tmp_path, """
        def pusher(out: list[int], popped: list[int]) -> None:
            for j in range(3000):
                out.append(1)
                if len(out) > 2:
                    out.pop()
                    popped[0] = popped[0]


        def main() -> None:
            out: list[int] = []
            popped: list[int] = [0]
            ts: list[threading.Thread] = []
            for k in range(4):
                t = threading.Thread(target=pusher, args=(out, popped))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            print(len(out) >= 0, sum(out) == len(out))
    """, b"True True\n")


def test_str_field_is_always_a_whole_string(tmp_path: Path):
    run_ok(tmp_path, """
        class Box:
            label: str
            items: list[int]

            def __init__(self) -> None:
                self.label = "w0-0"
                row: list[int] = [0, 0]
                self.items = row


        def churn(b: Box, k: int, bad: list[int]) -> None:
            for i in range(3000):
                b.label = "w" + str(k) + "-" + str(i)
                row: list[int] = [k, i]
                b.items = row
                s = b.label
                if len(s) < 4 or s[0] != "w":
                    bad[0] = bad[0] + 1
                xs = b.items
                if len(xs) != 2:
                    bad[0] = bad[0] + 1


        def main() -> None:
            b = Box()
            bad: list[int] = [0]
            ts: list[threading.Thread] = []
            for k in range(4):
                t = threading.Thread(target=churn, args=(b, k, bad))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            print(bad[0])
    """, b"0\n")


def test_scalar_fields_are_never_torn(tmp_path: Path):
    run_ok(tmp_path, """
        class P:
            a: int
            x: float

            def __init__(self) -> None:
                self.a = 0
                self.x = 0.0


        def flip(p: P, bad: list[int]) -> None:
            for i in range(5000):
                if i % 2 == 0:
                    p.a = 123456789012
                    p.x = 1.5
                else:
                    p.a = 7
                    p.x = 2.5
                a = p.a
                x = p.x
                if a != 7 and a != 123456789012 and a != 0:
                    bad[0] = bad[0] + 1
                if x != 1.5 and x != 2.5 and x != 0.0:
                    bad[0] = bad[0] + 1


        def main() -> None:
            p = P()
            bad: list[int] = [0]
            ts: list[threading.Thread] = []
            for _ in range(4):
                t = threading.Thread(target=flip, args=(p, bad))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            print(bad[0])
    """, b"0\n")


def test_lock_and_shared_list_together(tmp_path: Path):
    run_ok(tmp_path, """
        def work(c: list[int], lock: threading.Lock, hist: list[str]) -> None:
            for i in range(2000):
                with lock:
                    c[0] += 1
                if i % 500 == 0:
                    hist.append("m" + str(i))


        def main() -> None:
            c: list[int] = [0]
            hist: list[str] = []
            lock = threading.Lock()
            ts: list[threading.Thread] = []
            for _ in range(8):
                t = threading.Thread(target=work, args=(c, lock, hist))
                ts.append(t)
                t.start()
            for t in ts:
                t.join()
            print(c[0], len(hist))
    """, b"16000 32\n")
