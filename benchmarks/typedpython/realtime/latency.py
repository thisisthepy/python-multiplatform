"""#587 Work 2: worst-case latency of TypedPython code (agent proposal, not owner-confirmed).

Every case reports the mean, the p99.9 and the maximum, not only the mean:

- `control-aot`, `control-default`: a fixed-rate (1 kHz) control loop whose step is marked `@realtime`, compiled by the
  AOT mode (a native executable) and by the default mode (an extension module called from CPython). Two numbers per
  tick: the step's own run time, and the wake lateness (how late the tick starts after its deadline: the OS's part).
- `gc-pause`: the AOT cycle collector. One tick makes one garbage cycle of a cyclic-capable class while `live` tracked
  objects stay alive; a tick that triggers a collection pays for scanning every tracked object, which the max shows.
- `free-spike`: freeing a reference-counted chain of `n` objects at once (the release path).
- `alloc`: one object per tick on the heap (malloc/free, `heap-rc`) against the same object kept virtual.

Usage: `python benchmarks/typedpython/realtime/latency.py [--ticks N] [--json out.json] [--quick]` (from the repository
root, with the typedpython package importable, for example with the ksp project's venv). Results go to stdout as a
table, and to `--json` for benchmarks/results.
"""
from __future__ import annotations

import argparse
import json
import platform
import statistics
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "python-multiplatform-ksp" / "src" / "main" / "python"))

from typedpython import aot, pipeline  # noqa: E402
import builtins  # noqa: E402

# what typedpython_builtins.pth does in an installed environment: `@compiled` is the identity at run time
builtins.compiled = getattr(builtins, "compiled", lambda f=None, /, **_k: (lambda g: g) if f is None else f)

STEP = '''
@realtime
def step(n: int, k: float) -> float:
    x = 1.0
    v = 0.0
    for i in range(n):
        v = v - k * x * 0.001
        x = x + v * 0.001
    return x
'''

CONTROL_AOT = "import sys\nimport time\n\nfrom typedpython import realtime\n\n" + STEP + '''

def main() -> None:
    ticks = int(sys.argv[1])
    period = 0.001
    acc = 0.0
    start = time.perf_counter()
    for i in range(ticks):
        deadline = start + float(i + 1) * period
        rest = deadline - time.perf_counter()
        if rest > 0.0005:
            time.sleep(rest - 0.0005)
        while time.perf_counter() < deadline:
            pass
        a = time.perf_counter()
        acc += step(200, 4.0)
        b = time.perf_counter()
        print(a - deadline, b - a)
    print(acc)


if __name__ == "__main__":
    main()
'''

CONTROL_DEFAULT = "from typedpython import realtime\n\n" + STEP.replace("@realtime\ndef", "@compiled\n@realtime\ndef")

GC_PAUSE = '''
import sys
import time


class Node:
    __slots__ = ("v", "nxt")
    v: int
    nxt: "Node | None"

    def __init__(self, v: int, nxt: "Node | None") -> None:
        self.v = v
        self.nxt = nxt


def link(a: Node, b: Node) -> None:
    a.nxt = b


def main() -> None:
    live = int(sys.argv[1])
    ticks = int(sys.argv[2])
    keep: list[Node] = []
    for i in range(live):
        a = Node(i, None)
        b = Node(i, None)
        link(a, b)
        link(b, a)
        keep.append(a)
    total = 0
    for i in range(ticks):
        t = time.perf_counter()
        a = Node(i, None)
        b = Node(i, None)
        link(a, b)
        link(b, a)
        total += a.v
        print(time.perf_counter() - t)
    print(total + len(keep))


if __name__ == "__main__":
    main()
'''

FREE_SPIKE = '''
import sys
import time


class Cell:
    __slots__ = ("v", "nxt")
    v: int
    nxt: "Cell | None"

    def __init__(self, v: int, nxt: "Cell | None") -> None:
        self.v = v
        self.nxt = nxt


def chain(n: int) -> Cell:
    head = Cell(0, None)
    for i in range(1, n):
        head = Cell(i, head)
    return head


def main() -> None:
    n = int(sys.argv[1])
    rounds = int(sys.argv[2])
    total = 0
    for r in range(2 * rounds):
        size = n if r % 2 == 0 else 1
        t = time.perf_counter()
        head = chain(size)          # an odd round frees the n-cell chain of the round before (its last references)
        dt = time.perf_counter() - t
        total += head.v
        if r % 2 == 1:
            print(dt)
    print(total)


if __name__ == "__main__":
    main()
'''

ALLOC = '''
import sys
import time


class Q:
    __slots__ = ("a", "b")
    a: float
    b: float

    def __init__(self, a: float, b: float) -> None:
        self.a = a
        self.b = b


def keep(q: Q, box: list[Q]) -> None:
    box[0] = q


def main() -> None:
    ticks = int(sys.argv[1])
    box: list[Q] = [Q(0.0, 0.0)]
    s = 0.0
    for i in range(ticks):
        t = time.perf_counter()
        h = Q(float(i), 1.0)        # escapes into `box`: on the heap, the previous one freed
        keep(h, box)
        u = time.perf_counter()
        v = Q(float(i), 2.0)        # never escapes: virtual
        s += v.a + v.b
        w = time.perf_counter()
        print(u - t, w - u)
    last = box[0]
    print(s + last.a)


if __name__ == "__main__":
    main()
'''


def stats(xs: list[float]) -> dict[str, float]:
    """Mean, p99.9 and max, in microseconds."""
    s = sorted(xs)
    p999 = s[min(len(s) - 1, int(len(s) * 0.999))]
    return {"n": len(s), "mean_us": statistics.fmean(s) * 1e6, "p99.9_us": p999 * 1e6, "max_us": s[-1] * 1e6}


def run_aot(src: str, work: Path, name: str, *args: int, collector: bool = False) -> list[list[float]]:
    entry = work / f"{name}.py"
    entry.write_text(textwrap.dedent(src))
    exe = aot.build(entry, work / name, allow_collector=(name,) if collector else ())
    out = subprocess.run([str(exe), *map(str, args)], check=True, capture_output=True, text=True).stdout.split("\n")
    rows = [[float(x) for x in line.split()] for line in out if line.strip()][:-1]     # the last line is the checksum
    return rows


def control_default(work: Path, ticks: int) -> list[list[float]]:
    entry = work / "rt_default.py"
    entry.write_text(CONTROL_DEFAULT)
    result = pipeline.compile_module(entry, work / "ext")
    mod = pipeline.load(result)
    assert "step" in {f.name for f in result.module.functions}, result.skipped
    rows, period = [], 0.001
    start = time.perf_counter()
    for i in range(ticks):
        deadline = start + (i + 1) * period
        rest = deadline - time.perf_counter()
        if rest > 0.0005:
            time.sleep(rest - 0.0005)
        while time.perf_counter() < deadline:
            pass
        a = time.perf_counter()
        mod.step(200, 4.0)
        b = time.perf_counter()
        rows.append([a - deadline, b - a])
    return rows


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ticks", type=int, default=10000)
    ap.add_argument("--json", type=Path)
    ap.add_argument("--quick", action="store_true", help="small sizes, to check the harness")
    a = ap.parse_args()
    ticks = 500 if a.quick else a.ticks
    lives = (1000, 10000) if a.quick else (1000, 10000, 100000)
    chains = (1000, 10000) if a.quick else (1000, 10000, 100000, 1000000)
    res: dict[str, object] = {"platform": f"{platform.system()} {platform.machine()}", "python": platform.python_version(),
                              "ticks": ticks, "cases": {}}
    cases: dict[str, object] = res["cases"]          # type: ignore[assignment]
    with tempfile.TemporaryDirectory() as d:
        work = Path(d)
        rows = run_aot(CONTROL_AOT, work, "control", ticks)
        cases["control-aot"] = {"wake_lateness": stats([r[0] for r in rows]), "step": stats([r[1] for r in rows])}
        rows = control_default(work, ticks)
        cases["control-default"] = {"wake_lateness": stats([r[0] for r in rows]), "step": stats([r[1] for r in rows])}
        cases["gc-pause"] = {str(live): stats([r[0] for r in run_aot(GC_PAUSE, work, f"gc{live}", live, max(ticks, 4 * live),
                                                                  collector=True)])
                             for live in lives}
        cases["free-spike"] = {str(n): stats([r[0] for r in run_aot(FREE_SPIKE, work, f"free{n}", n, 20)])
                               for n in chains}
        rows = run_aot(ALLOC, work, "alloc", ticks)
        cases["alloc"] = {"heap-rc": stats([r[0] for r in rows]), "virtual": stats([r[1] for r in rows])}
    for case, body in cases.items():
        for k, s in body.items():                    # type: ignore[union-attr]
            print(f"{case:16} {k:14} n={s['n']:6}  mean {s['mean_us']:10.3f} us  p99.9 {s['p99.9_us']:10.3f} us  "
                  f"max {s['max_us']:10.3f} us")
    if a.json:
        a.json.write_text(json.dumps(res, indent=2) + "\n")


if __name__ == "__main__":
    main()
