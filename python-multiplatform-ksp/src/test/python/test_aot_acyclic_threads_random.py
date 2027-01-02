"""Design 6.3.6, rule 7, with random programs (#735): objects go to threads and come back by a queue, a list and a holder, and are tied
together. CPython runs each program with its threads at once, late and really parallel. One that closes a cycle there must be refused: without
the cycle collector a wrong "no cycle" is a leak that nobody sees. `TP_RANDOM_PROGRAMS=n` runs more than the default."""
import os
import queue
import random
import threading
from pathlib import Path

from typedpython import aot
from typedpython.aot import acyclic

HEAD = '''import queue
import threading


class N:
    v: int
    a: "N | None"
    b: "N | None"

    def __init__(self, v: int, a: "N | None") -> None:
        self.v = v
        self.a = a
        self.b = None


class H:
    n: N | None

    def __init__(self, n: N | None) -> None:
        self.n = n


'''
COUNT = int(os.environ.get("TP_RANDOM_PROGRAMS", "24"))


def _ops(r: random.Random, names: list[str], main: bool, k: int) -> list[str]:
    out: list[str] = []
    for _ in range(k):
        n, a, c = r.randrange(10 ** 6), r.choice(names), r.choice(names)
        kinds = ["putnew", "put", "get", "listnew", "list", "item", "holdnew", "held", "new", "tie", "tie"]
        out += {
            "putnew": [f"qu.put(N({n}, {c}))"],
            "put": [f"qu.put({c})"],
            "get": ["if not qu.empty():", f"    {a} = qu.get()"],
            "listnew": [f"xs.append(N({n}, {c}))"],
            "list": [f"xs.append({c})"],
            "item": ["if len(xs) > 0:", f"    {a} = xs[len(xs) - 1]"],
            "holdnew": [f"h.n = N({n}, {c})"],
            "held": [f"g{n} = h.n", f"if g{n} is not None:", f"    {a} = g{n}"],
            "new": [f"{a} = N({n}, {c})"],
            "tie": [f"{a}.{r.choice('ab')} = {c if c != a else f'N({n}, None)'}"],
        }[r.choice(kinds + ["tie", "get", "item", "held"] * main)]
    return ["    " + line for line in out]


def _program(seed: int) -> str:
    r = random.Random(seed)
    workers, lines = ["w0", "w1"][:r.choice([1, 2])], []
    for w in workers:
        lines += [f"def {w}(p: N, qu: queue.Queue[N], xs: list[N], h: H) -> None:", f"    z = N(2, {r.choice(['p', 'None'])})",
                  *_ops(r, ["p", "z"], False, r.randint(1, 3)), "", ""]
    lines += ["def main() -> None:", "    h = H(None)", "    xs: list[N] = []", "    qu: queue.Queue[N] = queue.Queue()",
              "    x = N(1000, None)", "    y = N(1001, None)", *_ops(r, ["x", "y"], True, r.randint(0, 1))]
    for k, w in enumerate(workers):
        lines += [f"    t{k} = threading.Thread(target={w}, args=({r.choice(['x', 'x', 'N(7, x)'])}, qu, xs, h))", f"    t{k}.start()",
                  *_ops(r, ["x", "y"], True, r.randint(0, 1))]
    lines += [f"    t{k}.join()" for k in range(len(workers))] + _ops(r, ["x", "y"], True, r.randint(1, 3))
    return HEAD + "\n".join(lines) + '\n\n\nif __name__ == "__main__":\n    main()\n'


class _Stopped(Exception):
    pass


class _AtOnce:
    def __init__(self, target, args) -> None:
        self.work = lambda: target(*args)

    def start(self) -> None:
        self.work()

    def join(self) -> None:
        pass


class _Late(_AtOnce):
    def start(self) -> None:
        pass

    def join(self) -> None:
        self.work()


class _Parallel(threading.Thread):
    def __init__(self, target, args) -> None:
        super().__init__(target=target, args=args, daemon=True)

    def join(self, timeout: float | None = None) -> None:
        super().join(10)


class _Queue(queue.Queue):
    def get(self, block: bool = True, timeout: float | None = None):
        try:
            return super().get(timeout=1)               # (another thread may have taken what `empty` saw)
        except queue.Empty:
            raise _Stopped from None


def _closes_a_cycle(source: str, thread: type) -> bool:
    """Whether a store of this run gave an object a reference to one that leads back to it."""
    space: dict = {"__name__": "program"}
    exec(source.replace("threading.Thread(", "Thread_(").replace("= queue.Queue()", "= Queue_()"), space)
    space.update(Thread_=thread, Queue_=_Queue)
    node, lock, found = space["N"], threading.RLock(), []

    def leads_to(start: object, end: object) -> bool:
        seen, todo = set(), [start]
        while todo:
            o = todo.pop()
            if o is end:
                return True
            if o is not None and id(o) not in seen:
                seen.add(id(o))
                todo += [o.__dict__.get("a"), o.__dict__.get("b")]
        return False

    def store(self: object, name: str, value: object) -> None:
        with lock:
            if name in ("a", "b") and value is not None and leads_to(value, self):
                found.append(name)
            object.__setattr__(self, name, value)

    node.__setattr__ = store
    try:
        space["main"]()
    except _Stopped:
        pass
    return bool(found)


def test_no_random_program_that_closes_a_cycle_is_shown_to_be_free_of_them(tmp_path: Path, monkeypatch):
    """The answer of the analysis is looked at and not the errors: a program may be refused for another reason as well."""
    monkeypatch.setattr(threading, "excepthook", lambda args: None)
    results: list[acyclic.Result] = []
    analyze = acyclic.analyze

    def record(*args):
        results.append(analyze(*args))
        return results[-1]

    monkeypatch.setattr(acyclic, "analyze", record)
    p = tmp_path / "prog.py"
    shown = cyclic = 0
    for seed in range(COUNT):
        source = _program(seed)
        p.write_text(source, encoding="utf-8")
        results.clear()
        try:
            aot.generate(p)
        except aot.AotError:
            pass
        free = all(x.shown and not x.why for x in results)      # (not analysed: nothing stores a reference outside `__init__`)
        cycle = any([_closes_a_cycle(source, t) for t in (_AtOnce, _Late, _Parallel, _Parallel)])
        shown, cyclic = shown + (free and bool(results)), cyclic + cycle
        assert not (cycle and free), f"seed {seed} closes a cycle:\n{source}"
    print(f"{COUNT} programs, {shown} shown, {cyclic} with a cycle")
    assert shown and cyclic, "the programs test nothing"
