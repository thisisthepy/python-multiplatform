"""Measure what the cost policy (typedpython/cost.py, #707) rests on: small functions compiled against interpreted.

    PYTHONPATH=python-multiplatform-ksp/src/main/python python benchmarks/typedpython/cost_policy.py

Each function runs turn about, compiled (with the policy off) and interpreted, 25 rounds of about 2 ms each; the minimum is
kept, so a loaded machine changes the numbers little. `policy` is what the policy decides: `C` (the module's name is the
compiled function), `helper` (compiled for compiled callers only) or `Python`. A line ends in `<-` when the decision loses
more than a tenth. That is expected where the argument decides (`total` of an empty list).
"""
from __future__ import annotations

import builtins
import tempfile
import time
from pathlib import Path

from typedpython import cost, frontend, pipeline, verify

if not hasattr(builtins, "compiled"):
    builtins.compiled = lambda f=None, /, **_k: (lambda g: g) if f is None else f       # type: ignore[attr-defined]

L = [1.5] * 1000
WORDS = "the quick brown fox jumps over " * 15
KEYS = ["a", "b"] * 50
# (signature, body, one tuple of arguments per run)
CASES: list[tuple[str, str, list[tuple]]] = [
    ("add1(x: float, y: float) -> float", "return x + y", [(1.5, 1.01)]),
    ("add4(x: float, y: float) -> float", "return x + y * y - x * y", [(1.5, 1.01)]),
    ("add8(x: float, y: float) -> float", "return x + y * y - x * y + x * x - y * 2.0 + x", [(1.5, 1.01)]),
    ("int1(x: int, y: int) -> int", "return x * y", [(1000, 7)]),
    ("int6(x: int, y: int) -> int", "return x + y - x * 2 + y * 3 - x", [(1000, 7)]),
    ("lcg(s: int) -> int", "return (s * 48271) % 2147483647", [(5,), (1500000000,)]),
    ("is_none(x: object) -> bool", "return x is None", [(3,)]),
    ("branch(x: int) -> int", "if x < 0:\n        return -1\n    return 1", [(5,)]),
    ("label(n: int) -> str", 'return f"{n}:"', [(5,)]),
    ("length(s: str) -> int", "return len(s)", [("abc",)]),
    ("words(s: str) -> int", "return len(s.split())", [("a b c",), (WORDS,)]),
    ("rounded(x: float) -> float", "return round(x, 2)", [(2.675,)]),
    ("item(xs: list[float], i: int) -> float", "return xs[i]", [(L[:4], 2), (L, 2)]),
    ("total(xs: list[float]) -> float", "t = 0.0\n    for x in xs:\n        t += x\n    return t", [([],), (L[:3],), (L[:30],)]),
    ("count(n: int) -> int", "t = 0\n    for i in range(n):\n        t += i\n    return t", [(0,), (1,), (10,)]),
    ("rounds(n: int) -> float", "t = 0.0\n    for i in range(n):\n        t += round(i * 0.123456, 3)\n    return t", [(100,)]),
    ("last(d: dict[str, int], ks: list[str]) -> object", "t: object = 0\n    for k in ks:\n        t = d[k]\n    return t",
     [({"a": 1, "b": 2}, KEYS)]),
    ("got(d: dict[str, int], ks: list[str]) -> object", "t: object = 0\n    for k in ks:\n        t = d.get(k, 0)\n    return t",
     [({"a": 1, "b": 2}, KEYS)]),
    ("fill(out: list[object], n: int) -> None", "for i in range(n):\n        out.append(i)\n    out.clear()", [([], 100)]),
]


def once(f, args: tuple, n: int) -> float:
    t = time.perf_counter_ns()
    for _ in range(n):
        f(*args)
    return (time.perf_counter_ns() - t) / n


def main() -> None:
    source = "\n\n".join(f"@compiled\ndef {head}:\n    {body}\n" for head, body, _ in CASES)
    with tempfile.TemporaryDirectory() as work:
        path = Path(work) / "costcases.py"
        path.write_text(source)
        proved, diags = verify.verify(frontend.lower(path))
        kept = {f.name: "C" if f.exported else "helper" for f in cost.apply(proved, diags)[0].functions}
        module = pipeline.load(pipeline.compile_module(path, Path(work) / "out", cost_rule=False))
        plain: dict = {}
        exec(compile(source, "costcases", "exec"), plain)
        for head, _body, runs in CASES:
            name = head.split("(")[0]
            if name in proved.skipped:
                print(f"{name:10} not compiled: {proved.skipped[name]}")
                continue
            for args in runs:
                n = max(20, min(20000, int(2e6 / max(once(plain[name], args, 50), 1))))
                c = p = float("inf")
                for _ in range(25):
                    c = min(c, once(getattr(module, name), args, n))
                    p = min(p, once(plain[name], args, n))
                policy = kept.get(name, "Python")
                lost = (p / c if policy == "C" else c / p) < 0.9
                print(f"{name:10} compiled {c:7.0f} ns  interpreted {p:7.0f} ns  {p / c:6.2f}x  {policy}{'  <-' if lost else ''}")


if __name__ == "__main__":
    main()
