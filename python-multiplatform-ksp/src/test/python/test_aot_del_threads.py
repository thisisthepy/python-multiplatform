"""TypedPython AOT, acyclic `__del__` (PR-D1a to D1d) together with threads (PR-T1a to T1c), #443 (docs/design/typedpython-aot.md
6.3.4 decision 7 and 4.4.1; agent proposal, not owner-confirmed).

An instance of a class with a finalizer may live inside one thread, or be handed to a thread as a fresh argument (the thread
holds the only reference, so the finalizer runs on that thread, as in CPython, where the Thread drops its arguments at the end of
`run`). It may not be shared between threads (`aot/thread-share`): the finalizer would run on whichever thread drops the last
reference, and a container lock could be held when a shared container drops it. Each refusal names the root that shares it.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from test_aot_tier_t1a import refused, threaded_diff

D = '''
class D:
    tag: str

    def __init__(self, tag: str) -> None:
        self.tag = tag

    def __del__(self) -> None:
        print("del", self.tag)


class H:
    d: D

    def __init__(self, d: D) -> None:
        self.d = d


'''

SHARED = {
    "argument": '''
def f(d: D) -> None:
    print(d.tag)


def main() -> None:
    d = D("a")
    t = threading.Thread(target=f, args=(d,))
    t.start()
    t.join()
''',
    "list_of_them": '''
def f(ds: list[D]) -> None:
    print(len(ds))


def main() -> None:
    ds = [D("a"), D("b")]
    t = threading.Thread(target=f, args=(ds,))
    t.start()
    t.join()
''',
    "field_of_a_shared_object": '''
def f(h: H) -> None:
    h.d = D("c")


def main() -> None:
    h = H(D("a"))
    t = threading.Thread(target=f, args=(h,))
    t.start()
    t.join()
''',
}


@pytest.mark.parametrize("name", sorted(SHARED))
def test_a_finalizable_instance_shared_between_threads_is_refused(tmp_path: Path, name: str):
    assert "aot/thread-share" in refused(tmp_path, D + SHARED[name])


def test_a_finalizable_instance_inside_one_thread_runs_its_finalizer_there(tmp_path: Path):
    threaded_diff(tmp_path, D + '''
def f(k: int) -> None:
    d = D(str(k))
    print(d.tag)


def main() -> None:
    a = threading.Thread(target=f, args=(1,))
    b = threading.Thread(target=f, args=(2,))
    a.start()
    b.start()
    a.join()
    b.join()
    print("end")
''', sort_stdout=True)


def test_a_fresh_finalizable_argument_is_a_transfer(tmp_path: Path):
    threaded_diff(tmp_path, D + '''
def f(d: D) -> None:
    print(d.tag)


def main() -> None:
    t = threading.Thread(target=f, args=(D("x"),))
    t.start()
    t.join()
    print("end")
''')
