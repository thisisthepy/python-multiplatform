"""Shrinking a failing list of choices, never the value (SPEC N-18, #736).

Simpler means shorter, then smaller choices from the left (0 is always the simplest answer, see values.py).
"""
from collections.abc import Callable

_SPANS = (16, 8, 6, 5, 4, 3, 2, 1)


def shrink(choices: list[int], attempt: Callable[[list[int]], list[int] | None],
           budget: int = 1500) -> tuple[list[int], int]:
    """`attempt(cs)` replays `cs` and returns the choices it used when the run fails in the same way, else None.
    Returns (the simplest failing list found, the number of reruns; at most `budget`)."""
    best = list(choices)
    reruns = 0

    def accept(cand: list[int]) -> bool:
        nonlocal best, reruns
        if reruns >= budget or (len(cand), cand) >= (len(best), best):
            return False
        reruns += 1
        got = attempt(cand)
        if got is None or (len(got), got) >= (len(best), best):
            return False
        best = got
        return True

    improved = True
    while improved and reruns < budget:
        improved = False
        for size in _SPANS:  # delete a span: removes whole elements
            i = len(best) - size
            while i >= 0:
                if accept(best[:i] + best[i + size:]):
                    improved = True
                    i = min(i, len(best) - size)
                else:
                    i -= 1
        for size in (5, 4, 3, 2):  # replace a span by zeros: the simplest element of the same shape
            for i in range(len(best) - size + 1):
                if any(best[i:i + size]) and accept(best[:i] + [0] * size + best[i + size:]):
                    improved = True
        for value in sorted({v for v in best if v and best.count(v) > 1}, reverse=True):  # equal choices together: two equal elements
            for low in range(min(value, 6)):
                if accept([low if v == value else v for v in best]):
                    improved = True
                    break
        i = 0
        while i < len(best):  # lower one choice: 0 first, then bisect
            hi = best[i]
            if hi and accept(best[:i] + [0] + best[i + 1:]):
                improved = True
            elif hi:
                lo = 0
                for small in range(1, min(hi, 6)):  # a property that is not monotone: try the next small values
                    if accept(best[:i] + [small] + best[i + 1:]):
                        improved = True
                        hi = lo = min(small, best[i]) if i < len(best) else small
                        break
                while hi - lo > 1 and i < len(best):
                    mid = (lo + hi) // 2
                    if accept(best[:i] + [mid] + best[i + 1:]):
                        improved = True
                        hi = min(mid, best[i]) if i < len(best) else mid
                    else:
                        lo = mid
            i += 1
    return best, reruns
