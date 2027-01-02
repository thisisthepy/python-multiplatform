"""`@spec` and `assume` (SPEC N-18, #736). Standard library only."""
import ast
import inspect
import textwrap
from collections.abc import Callable
from dataclasses import dataclass


class Rejected(BaseException):
    """Raised by `assume` when its condition is false; a BaseException so a body's `except Exception` keeps out of it."""


def assume(condition: object) -> None:
    if not condition:
        raise Rejected


@dataclass(frozen=True)
class Spec:
    sentence: str
    id: str
    why: str
    function: Callable
    module: str
    line: int
    unwritten: bool
    path: str = ""


def _unwritten(function: Callable) -> bool:
    """True when the body is only `...`, a docstring or `pass`."""
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    except (OSError, TypeError, SyntaxError):
        return False
    body = tree.body[0].body
    return all(isinstance(s, ast.Pass) or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)
                                           and (s.value.value is ... or isinstance(s.value.value, str)))
               for s in body)


def spec(sentence: str, *, id: str = "", why: str = ""):
    if callable(sentence) or not isinstance(sentence, str) or not sentence.strip():
        raise TypeError('@spec needs a sentence: @spec("what must always hold", id="NAME-1")')

    def mark(function):
        try:
            path = inspect.getsourcefile(function) or ""
        except TypeError:
            path = ""
        code = function.__code__
        function.__typedpython_spec__ = Spec(sentence, id, why, function, function.__module__,
                                             code.co_firstlineno, _unwritten(function), path)
        return function

    return mark
