"""Functions of a native library, called from Python (issue #443, docs/design/typedpython-aot-native-library.md; the names are
an agent proposal, not owner-confirmed).

    from typedpython import extern
    lib = extern.library("mathlib")

    @lib.function("add")
    def add(a: int, b: int) -> int: ...

In CPython the first call loads the shared library with `ctypes`; `typedpython aot-build` compiles the same text to a direct
C call of a static library (`aotextern.py`). The parameters and the result are `int` (int64_t), `float` (double) or
`bool` (uint8_t). The library is looked for beside the file that declares the function, then in each folder of the
environment variable TYPEDPYTHON_EXTERN_PATH. Nothing is loaded before the first call, so an import never fails for it.
"""
from __future__ import annotations

import contextlib
import functools
import inspect
import os
import sys
import threading
import typing
from collections.abc import Callable
from pathlib import Path

TYPES = (int, float, bool)
VARIABLE = "TYPEDPYTHON_EXTERN_PATH"


def type_message(function: str, kind: str) -> str:
    return f"`{function}` has a parameter or result of type `{kind}`; an extern function takes and returns int, float and bool"


def plain_message(function: str) -> str:
    return f"the extern function `{function}` takes plain parameters without defaults"


def overflow_message(function: str, parameter: str) -> str:
    return f"the argument `{parameter}` of `{function}` does not fit in 64 bits"


def file_name(name: str) -> str:
    """What the shared library `name` is called on this system."""
    if sys.platform == "win32":
        return f"{name}.dll"
    return f"lib{name}.dylib" if sys.platform == "darwin" else f"lib{name}.so"


_locks: dict[str, threading.RLock] = {}        # by the library: two modules may declare one


class Library:
    """A native library. Its functions are called by one thread at a time; `thread_safe`: its author says that any may."""

    def __init__(self, name: str, *, thread_safe: bool = False) -> None:
        self.name, self.thread_safe = name, thread_safe
        self._loaded: typing.Any = None
        self._loading = threading.Lock()
        self._calls: typing.Any = contextlib.nullcontext() if thread_safe else _locks.setdefault(name, threading.RLock())

    def _load(self, beside: str) -> typing.Any:
        import ctypes

        with self._loading:
            if self._loaded is None:
                folders = [Path(beside).resolve().parent]
                folders += [Path(p) for p in os.environ.get(VARIABLE, "").split(os.pathsep) if p]
                found = next((p for f in folders if (p := f / file_name(self.name)).is_file()), None)
                if found is None:
                    raise ImportError(f"extern library '{self.name}' not found; searched: "
                                      + ", ".join(str(f / file_name(self.name)) for f in folders))
                self._loaded = ctypes.CDLL(str(found))
            return self._loaded

    def function[**P, R](self, symbol: str) -> Callable[[Callable[P, R]], Callable[P, R]]:
        """The decorator of a function without a body: a call runs the C function `symbol`."""
        return lambda declared: typing.cast("Callable[P, R]", _bind(self, symbol, declared))


def library(name: str, *, thread_safe: bool = False) -> Library:
    return Library(name, thread_safe=thread_safe)


def _bind(lib: Library, symbol: str, declared: typing.Any) -> Callable[..., typing.Any]:
    name, code = declared.__name__, declared.__code__
    parameters = code.co_varnames[:code.co_argcount]
    if declared.__defaults__ or code.co_kwonlyargcount or code.co_posonlyargcount \
            or code.co_flags & (inspect.CO_VARARGS | inspect.CO_VARKEYWORDS):
        raise TypeError(plain_message(name))
    native: typing.Any = None
    kinds: list[type] = []

    def prepare() -> typing.Any:
        nonlocal native
        import ctypes

        hints = typing.get_type_hints(declared)
        types = [hints.get(p) for p in (*parameters, "return")]
        for t in types:
            if t not in TYPES:
                raise TypeError(type_message(name, getattr(t, "__name__", str(t))))
        try:
            found = lib._load(code.co_filename)[symbol]
        except AttributeError:
            raise ImportError(f"extern library '{lib.name}' has no symbol '{symbol}'") from None
        c = {int: ctypes.c_int64, float: ctypes.c_double, bool: ctypes.c_uint8}
        found.argtypes, found.restype = [c[t] for t in types[:-1]], c[types[-1]]
        kinds[:] = types
        native = found
        return found

    def convert(value: typing.Any, kind: type, parameter: str) -> typing.Any:
        if kind is float:
            return float(value)
        if kind is int and not -2**63 <= value < 2**63:
            raise OverflowError(overflow_message(name, parameter))      # ctypes would cut it
        return value

    @functools.wraps(declared)
    def call(*args: typing.Any, **named: typing.Any) -> typing.Any:
        if named or len(args) != len(parameters):
            declared(*args, **named)            # a wrong call is the `TypeError` of any Python function
            args = (*args, *(named[p] for p in parameters[len(args):]))
        run = native or prepare()
        given = [convert(v, k, p) for v, k, p in zip(args, kinds, parameters)]
        with lib._calls:
            result = run(*given)
        return bool(result) if kinds[-1] is bool else result

    return call

