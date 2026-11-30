"""A small library for `AotLibraryCallTest`: str, list[str] and list[list[str]] across the boundary (ABI version 5, #443).

A str is UTF-8 bytes and a length at the C level (Kotlin: String, encoded and decoded strictly), and list[str] the counted
handle StrList, whose items are under a per-list lock in the library. Compiled with `python -m typedpython aot-lib` and
also run by plain CPython, where the test's expected values come from. Agent proposal, not owner-confirmed.
"""


def greet(name: str) -> str:
    return "hello, " + name + "!"


def measure(s: str, k: int) -> tuple[int, str]:
    return len(s), s * k


def lone(n: int) -> str:
    return "ab" + chr(n)


def upper_all(xs: list[str]) -> list[str]:
    return [x.upper() for x in xs]


def joined(xs: list[str], sep: str) -> str:
    return sep.join(xs)


def put(xs: list[str], i: int, s: str) -> None:
    xs[i] = s


def widths(m: list[list[str]]) -> int:
    n = 0
    for row in m:
        for s in row:
            n += len(s)
    return n


def table(n: int) -> list[list[str]]:
    out: list[list[str]] = []
    for i in range(n):
        out.append([str(i), "x" * i])
    return out
