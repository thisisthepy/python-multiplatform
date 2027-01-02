"""Trying a spec's function on made values, in this process (SPEC N-18, #736). `run.py` calls it in a child process."""
import linecache
import os
from collections.abc import Callable
from dataclasses import dataclass, field

from typedpython.spec.core import Rejected
from typedpython.spec.shrink import shrink
from typedpython.spec.values import Choices, Draws, draw, parameters

EDGE_RUNS = 40
MAX_REJECTED_PER_VALUE = 10


@dataclass
class Outcome:
    status: str  # tested, violated, no-value
    tries: int
    valid: int
    choices: list[int] = field(default_factory=list)
    arguments: dict[str, str] = field(default_factory=dict)
    error: str | None = None
    detail: str = ""


def _safe_repr(v) -> str:
    try:
        return repr(v)
    except Exception as e:
        return f"<repr failed: {type(e).__name__}>"


def signature(e: BaseException, function: Callable) -> tuple:
    """Same exception type and same line in the spec or below it (the deepest frame)."""
    tb = e.__traceback__
    while tb is not None and tb.tb_frame.f_code is not function.__code__:
        tb = tb.tb_next
    tb = tb or e.__traceback__
    while tb is not None and tb.tb_next is not None:
        tb = tb.tb_next
    where = (tb.tb_frame.f_code.co_filename, tb.tb_lineno) if tb is not None else ("", 0)
    return (f"{type(e).__module__}.{type(e).__qualname__}",) + where


def describe(e: BaseException) -> str:
    tb = e.__traceback__
    while tb is not None and tb.tb_next is not None:
        tb = tb.tb_next
    text = type(e).__name__ + (f": {e}" if str(e) else "")
    if tb is not None:
        src = linecache.getline(tb.tb_frame.f_code.co_filename, tb.tb_lineno).strip()
        text += f" at {os.path.basename(tb.tb_frame.f_code.co_filename)}:{tb.tb_lineno}" + (f": {src}" if src else "")
    return text


def explore(function: Callable, *, seed: int, count: int = 200, replay: list[int] | None = None, budget: int = 1500,
            emit: Callable[[dict], None] | None = None) -> Outcome:
    """`emit`, when given, is told before each try ({"k": "b", ...}) and at each better shrink ({"k": "best", ...})."""
    params = parameters(function)

    def one(ch: Choices):
        """-> ("ok" | "rejected" | "fail", exception or None, reprs); drawing errors are not the spec's."""
        kwargs = {n: draw(t, ch) for n, t in params.items()}
        reprs = {n: _safe_repr(v) for n, v in kwargs.items()}
        if emit:
            emit({"k": "b", "c": ch.chosen, "a": reprs})
        try:
            function(**kwargs)
        except Rejected:
            return "rejected", None, reprs
        except KeyboardInterrupt:
            raise
        except BaseException as e:
            return "fail", e, reprs
        return "ok", None, reprs

    def violated(ch, e, reprs, tries, valid, note=""):
        return Outcome("violated", tries, valid, list(ch.chosen), reprs, describe(e), note)

    if replay is not None:
        ch = Choices(replay=replay)
        kind, e, reprs = one(ch)
        if kind == "fail":
            return violated(ch, e, reprs, 1, 1)
        if kind == "rejected":
            return Outcome("no-value", 1, 0, list(ch.chosen), reprs, None, "the example does not meet the assumptions")
        return Outcome("tested", 1, 1, list(ch.chosen), reprs, None, "the example does not fail")

    valid = run = 0
    draws = Draws(seed, min(EDGE_RUNS, count))
    while valid < count and run < count * MAX_REJECTED_PER_VALUE:
        ch = draws.next()
        run += 1
        kind, e, reprs = one(ch)
        if kind == "rejected":
            continue
        valid += 1
        draws.met(ch)
        if kind == "fail":
            break
    else:
        if valid == 0:
            return Outcome("no-value", run, 0, detail=f"assume never held in {run} tries")
        note = f"{valid} values tried" + (f" of the {count} asked for" if valid < count else "") + (f", {run - valid} rejected by assume" if run > valid else "")
        return Outcome("tested", run, valid, detail=note)

    want = signature(e, function)

    def attempt(cs: list[int]):
        c = Choices(replay=cs)
        k, e2, r2 = one(c)
        if k == "fail" and signature(e2, function) == want:
            if emit:
                emit({"k": "best", "c": c.chosen, "a": r2, "e": describe(e2)})
            return list(c.chosen)
        return None

    if emit:
        emit({"k": "found", "c": ch.chosen, "a": reprs, "e": describe(e), "t": run})
    best, reruns = shrink(ch.chosen, attempt, budget)
    final = Choices(replay=best)
    kind, e2, r2 = one(final)
    if kind != "fail":  # cannot happen unless the body is not deterministic; keep the unshrunk example
        return violated(ch, e, reprs, run, valid, "the shrunk example did not fail again; this is the first one found")
    return violated(final, e2, r2 or reprs, run, valid, f"shrunk in {reruns} reruns")
