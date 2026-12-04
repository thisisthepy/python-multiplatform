"""The exception class table of the AOT mode and the shape of a `raise` (docs/design/typedpython-aot.md 4.3.3, tier S3;
agent proposal, not owner-confirmed).

Every class gets a dense id by a pre-order walk of the class tree (parents first, children in definition order), so a
class and all its subclasses are the contiguous range `[id, id + size)`: `except C` (S3b) is one unsigned subtraction
and compare. The ids are the `TPA_<Class>` numbers of `runtime/tp_aot.h` (a test keeps the two equal). Pure `ast`, no
imports of the rest of the package, so the front end, the program checker and `aotcheck` can all use it."""
from __future__ import annotations

import ast
from dataclasses import dataclass

# (class, parent) in definition order. `SystemExit` is a child of BaseException and not of Exception, as in CPython.
_TREE: tuple[tuple[str, str | None], ...] = (
    ("BaseException", None),
    ("Exception", "BaseException"),
    ("ArithmeticError", "Exception"),
    ("ZeroDivisionError", "ArithmeticError"),
    ("OverflowError", "ArithmeticError"),
    ("LookupError", "Exception"),
    ("IndexError", "LookupError"),
    ("KeyError", "LookupError"),
    ("ValueError", "Exception"),
    ("UnicodeError", "ValueError"),
    ("UnicodeEncodeError", "UnicodeError"),
    ("UnicodeDecodeError", "UnicodeError"),
    ("TypeError", "Exception"),
    ("RuntimeError", "Exception"),
    ("AssertionError", "Exception"),
    ("MemoryError", "Exception"),
    ("SystemExit", "BaseException"),
)


def _numbering() -> tuple[dict[str, int], dict[str, int], dict[str, str | None]]:
    children: dict[str | None, list[str]] = {}
    for name, parent in _TREE:
        children.setdefault(parent, []).append(name)
    ids: dict[str, int] = {}
    sizes: dict[str, int] = {}

    def walk(name: str) -> None:
        ids[name] = len(ids) + 1                       # 0 is "no exception"
        for c in children.get(name, ()):
            walk(c)
        sizes[name] = len(ids) + 1 - ids[name]

    for root in children[None]:
        walk(root)
    return ids, sizes, dict(_TREE)


ID, SIZE, PARENT = _numbering()
CLASSES = tuple(sorted(ID, key=ID.__getitem__))

# Classes the program may raise: a constructor of zero arguments or one message. The Unicode* errors take five
# arguments in CPython (`UnicodeEncodeError("x")` is a TypeError), so they are not raisable here.
RAISABLE = frozenset(CLASSES) - {"SystemExit", "UnicodeEncodeError", "UnicodeDecodeError"}

# builtin exception classes outside the table (their str / args / exit rules differ, or AOT never raises them)
OUTSIDE = frozenset({"KeyboardInterrupt", "StopIteration", "StopAsyncIteration", "OSError", "IOError", "EnvironmentError",
                     "RecursionError", "NotImplementedError", "AttributeError", "NameError", "UnboundLocalError",
                     "ImportError", "ModuleNotFoundError", "EOFError", "FloatingPointError", "BufferError",
                     "GeneratorExit", "SyntaxError", "SystemError", "ReferenceError", "FileNotFoundError",
                     "PermissionError", "TimeoutError", "ExceptionGroup", "BaseExceptionGroup", "Warning",
                     "UserWarning", "DeprecationWarning", "RuntimeWarning"})


@dataclass(frozen=True)
class RaiseForm:
    """`raise C`, `raise C()` or `raise C(arg)`: `cls` the class, `args` the call's arguments (at most one)."""

    cls: str
    args: tuple[ast.expr, ...]


@dataclass(frozen=True)
class Refusal:
    rule: str
    name: str
    message: str


def classify_raise(node: ast.Raise, is_builtin) -> RaiseForm | Refusal:
    """The form of a `raise` statement, or why it is refused. `is_builtin(name)`: the name is the builtin (not bound
    by the program: a parameter, a local, a function, a class or a constant of that name)."""
    if node.exc is None:
        return Refusal("aot/exc-reraise", "raise", "a bare `raise` outside an `except` handler is CPython's "
                       "RuntimeError (`No active exception to reraise`); there are no handlers in the AOT mode yet")
    if node.cause is not None:
        return Refusal("aot/exception", "raise from", "`raise ... from ...` is not compiled yet (#443 S3b)")
    e = node.exc
    name, args, kws = (e.func.id, tuple(e.args), e.keywords) if isinstance(e, ast.Call) and isinstance(e.func, ast.Name) \
        else (e.id, (), []) if isinstance(e, ast.Name) else (None, (), [])
    if name is None:
        return Refusal("aot/exc-type", "raise", f"`raise {ast.unparse(e)}`: only `raise C`, `raise C()` and "
                       "`raise C(message)` of a built-in exception class are compiled (anything else that is not "
                       "an exception instance is CPython's TypeError)")
    if not is_builtin(name) or not (name in ID or name in OUTSIDE):
        return Refusal("aot/exc-type", name, f"`raise {name}`: `{name}` is not a built-in exception class "
                       "(user exception classes are not compiled yet, #443 S3d; anything else that is not an "
                       "exception is CPython's TypeError)")
    if name in OUTSIDE:
        return Refusal("aot/exc-base", name, f"`{name}` is outside the exception table of the AOT mode (its text and "
                       "exit rules differ, or the AOT mode never raises it)")
    if kws or any(isinstance(a, ast.Starred) for a in args):
        return Refusal("aot/exc-args", name, f"`{name}(...)` takes positional arguments only")
    if name == "SystemExit":
        if len(args) > 1:
            return Refusal("aot/exc-args", name, "`SystemExit` takes at most one argument (a tuple code is printed by CPython)")
    elif name not in RAISABLE or len(args) > 1:
        return Refusal("aot/exc-args", name, f"`{name}` takes no argument or one message in the AOT mode")
    return RaiseForm(name, args)
