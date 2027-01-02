"""Facts about whole numbers with a proof that is checked apart (#736 stage 3; agent proposal, not owner-confirmed).

A `Lin` is a sum of whole multiples of unknowns and a constant; a constraint says that it is `<= 0`. `refute(constraints)` looks for
a reason why no whole numbers fulfil all of them, by eliminating one unknown after another, and gives it as a list of steps. It
may fail to find one that exists, never the other way round: `check` goes through the steps with nothing but additions and one
rounding, and only its word counts. Each step is a sum of earlier constraints with positive factors, divided by a number that divides
every factor of the unknowns; the constant is then rounded up, which whole numbers allow. The last one says `c <= 0` of a positive c.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from math import gcd

MOST_ROWS = 400             # constraints at one time; more: no answer


@dataclass(frozen=True)
class Lin:
    terms: Mapping[str, int] = field(default_factory=dict)
    const: int = 0

    def __add__(self, other: "Lin | int") -> "Lin":
        other = other if isinstance(other, Lin) else Lin({}, other)
        terms = dict(self.terms)
        for name, k in other.terms.items():
            terms[name] = terms.get(name, 0) + k
        return Lin({n: k for n, k in terms.items() if k}, self.const + other.const)

    def __mul__(self, k: int) -> "Lin":
        return Lin({n: k * v for n, v in self.terms.items()} if k else {}, k * self.const)

    def __neg__(self) -> "Lin":
        return self * -1

    def __sub__(self, other: "Lin | int") -> "Lin":
        return self + (-other if isinstance(other, Lin) else -other)


Step = tuple[tuple[tuple[int, int], ...], int]          # ((number of a constraint or step, its factor), ...), the divisor


def check(constraints: Sequence[Lin], steps: Sequence[Step]) -> bool:
    """Do the steps show that no whole numbers fulfil all of `constraints` (each `<= 0`)?"""
    known = [(dict(c.terms), c.const) for c in constraints]
    for parts, divisor in steps:
        if divisor < 1 or not parts:
            return False
        terms: dict[str, int] = {}
        const = 0
        for at, factor in parts:
            if factor < 1 or not 0 <= at < len(known):
                return False
            for name, k in known[at][0].items():
                terms[name] = terms.get(name, 0) + factor * k
            const += factor * known[at][1]
        if any(k % divisor for k in terms.values()):
            return False
        known.append(({n: k // divisor for n, k in terms.items() if k}, -(-const // divisor)))
    return bool(steps) and not known[-1][0] and known[-1][1] > 0


def refute(constraints: Sequence[Lin]) -> list[Step] | None:
    """Steps that `check` accepts, or None when none were found."""
    steps: list[Step] = []
    rows: dict[tuple[tuple[str, int], ...], tuple[int, int]] = {}          # the terms -> (the strongest constant, its number)
    done: list[Step] = []

    def add(terms: Mapping[str, int], const: int, parts: tuple[tuple[int, int], ...]) -> None:
        divisor = gcd(*terms.values()) if terms else 1
        terms = {n: k // divisor for n, k in terms.items()}
        const = -(-const // divisor)
        if not terms and const <= 0:
            return
        key = tuple(sorted(terms.items()))
        if key in rows and rows[key][0] >= const:
            return
        if parts[0][1] == 1 and len(parts) == 1 and divisor == 1:
            number = parts[0][0]
        else:
            steps.append((parts, divisor))
            number = len(constraints) + len(steps) - 1
        rows[key] = (const, number)
        if not terms and not done:
            done.append(steps[-1] if number >= len(constraints) else ((parts), divisor))

    for at, c in enumerate(constraints):
        add(c.terms, c.const, ((at, 1),))
    while not done:
        names = {n for key in rows for n, _ in key}
        if not names or len(rows) > MOST_ROWS:
            return None
        counts = {n: [0, 0] for n in names}
        large: set[str] = set()                     # (with a factor other than 1: what whole numbers allow can get lost, so later)
        for key in rows:
            for n, k in key:
                counts[n][k > 0] += 1
                if abs(k) > 1:
                    large.add(n)
        name = min(sorted(names), key=lambda n: (n in large, counts[n][0] * counts[n][1] - sum(counts[n])))
        old = list(rows.items())
        above = [(dict(key), c, at) for key, (c, at) in old if dict(key).get(name, 0) > 0]
        below = [(dict(key), c, at) for key, (c, at) in old if dict(key).get(name, 0) < 0]
        rows = {key: v for key, v in old if name not in dict(key)}
        for a, ca, ia in above:
            for b, cb, ib in below:
                g = gcd(a[name], -b[name])
                fa, fb = -b[name] // g, a[name] // g
                total = {n: fa * a.get(n, 0) + fb * b.get(n, 0) for n in {*a, *b}}
                add({n: k for n, k in total.items() if k}, fa * ca + fb * cb, ((ia, fa), (ib, fb)))
                if done:
                    break
            if done:
                break
    if () in rows and rows[()][1] < len(constraints):           # one of the constraints says it by itself
        return [(((rows[()][1], 1),), 1)]
    return steps[:rows[()][1] - len(constraints) + 1]
