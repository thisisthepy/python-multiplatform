"""A small library for `AotLibraryCallTest`: lists of lists across the boundary (ABI version 4, #443).

`list[list[int]]` and `list[list[float]]` parameters and results (Kotlin: IntListList with IntList rows, F64ListList with
F64List rows). The library only reads a list-of-lists parameter (a function that writes one is not exported); it may write
the elements of a row, which is shared as in Python. Compiled with `python -m typedpython aot-lib` and also run by plain
CPython, where the test's expected values come from. Agent proposal, not owner-confirmed.
"""


def total(m: list[list[int]]) -> int:
    s = 0
    for row in m:
        for v in row:
            s += v
    return s


def grid(n: int) -> list[list[int]]:
    out: list[list[int]] = []
    for i in range(n):
        row = [0] * 3
        for j in range(3):
            row[j] = i * 10 + j
        out.append(row)
    return out


def bump(m: list[list[int]], v: int) -> None:
    r = m[0]
    r[0] = v


def scaled(m: list[list[float]], f: float) -> list[list[float]]:
    out: list[list[float]] = []
    for row in m:
        out.append([v * f for v in row])
    return out


def same(m: list[list[float]]) -> list[list[float]]:
    return m
