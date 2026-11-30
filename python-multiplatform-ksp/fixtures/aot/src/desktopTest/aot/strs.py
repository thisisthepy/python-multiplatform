"""A small library for `AotLibraryCallTest`: str, list[str] list[list[str]] (ABI version 5) and dicts with a str key or value
and `str | None`, list[str | None] (ABI version 6) across the boundary (#443).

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


def counts(xs: list[str]) -> dict[str, int]:
    d: dict[str, int] = {}
    for x in xs:
        d[x] = d.get(x, 0) + 1
    return d


def score(d: dict[str, int], w: str) -> int:
    return d[w]


def names(n: int) -> dict[int, str]:
    out: dict[int, str] = {}
    for i in range(n):
        out[i * 3] = "n" + str(i) + "\u00e9"
    return out


def opt(s: str | None) -> str | None:
    if s is None:
        return None
    return s + "!"


def holes(n: int) -> list[str | None]:
    out: list[str | None] = []
    for i in range(n):
        if i % 2 == 1:
            out.append(None)
        else:
            out.append(str(i))
    return out
