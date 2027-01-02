"""Functions of a native library, called from Python (issue #443, docs/design/typedpython-aot-native-library.md; the names are
an agent proposal, not owner-confirmed).

    from typedpython import extern
    lib = extern.library("mathlib")

    @lib.function("add")
    def add(a: int, b: int) -> int: ...

In CPython the first call loads the shared library with `ctypes`; `typedpython aot-build` compiles the same text to a direct
C call of a static library (`aotextern.py`). The types and what the C function sees:

    int, float, bool                int64_t, double, uint8_t; as a result too
    str, bytes                      const char *p, int64_t n: n bytes (UTF-8 of a str), with no NUL after them
    list[int], list[float]          const int64_t *p, int64_t n / const double *p, int64_t n
    a handle (see below)            void *; as a result too
    extern.Data (see below)         const void *p, int64_t n; as a parameter only
    None, as a result only          void
    a result of str, bytes or list  void, and two more parameters T **out, int64_t *n: memory of the library, which is copied
                                    and given back with `void NAME_free(void *)` of the library NAME (not for NULL)

A function that can fail is declared so, with the classes it may raise:

    @lib.function("open_it", fallible=True, raises=(ValueError,))
    def open_it(path: str) -> int: ...

It returns int32_t, 0 for success, and gives any result through `T *out` (or the two parameters above). After a failure
`int32_t NAME_last_error(const char **class_name, const char **message)` tells the error of the calling thread. A class that
`raises` does not name becomes `RuntimeError("CLASS: MESSAGE")`.

An object of the library is a handle, a class without a body of its own:

    @lib.handle(release="thing_free")
    class Thing: ...

`void thing_free(void *)` gets the pointer once: when the last reference to the object goes, or at the end of `with`. After
that a use of the object is a `ValueError`.

The path of a file that lies beside the program, such as the weights of a model, is

    path = extern.beside("model.gguf")

In CPython that is the folder of the file that calls it, in an executable of `aot-build` the folder of the executable
(`--beside FILE` copies a file there). It is a path to give to a library; whether the file is there is not looked at.

A library that reads memory instead of a path gets the bytes of such a file, which are not copied:

    @lib.function("open_it")
    def open_it(model: extern.Data) -> Thing: ...

    thing = open_it(extern.data("model.gguf"))

The file is mapped, read only, and stays until the program ends, so the library may keep the pointer. `aot-build --inside FILE` puts the
file into the executable itself, and the same text finds it there.

An argument is read only, and for the length of the call. The library is looked for beside the file that declares the function, then in each folder of the
environment variable TYPEDPYTHON_EXTERN_PATH. Nothing is loaded before the first call, so an import never fails for it.
"""
from __future__ import annotations

import builtins
import contextlib
import functools
import inspect
import os
import sys
import threading
import typing
from collections.abc import Callable
from pathlib import Path

SCALARS = (int, float, bool)
TYPES = (*SCALARS, str, bytes, list[int], list[float])
VARIABLE = "TYPEDPYTHON_EXTERN_PATH"


def type_message(function: str, kind: str) -> str:
    return (f"`{function}` has a parameter or result of type `{kind}`; an extern function takes and returns int, float, bool, "
            "str, bytes, list[int], list[float] and a handle of its library, takes an `extern.Data`, and may return None")


def plain_message(function: str) -> str:
    return f"the extern function `{function}` takes plain parameters without defaults"


def overflow_message(function: str, parameter: str) -> str:
    return f"the argument `{parameter}` of `{function}` does not fit in 64 bits"


def element_message(function: str, parameter: str) -> tuple[str, str]:
    """The message around the index of the element."""
    return "element ", f" of the list argument `{parameter}` of `{function}` does not fit in 64 bits"


def no_data_message(name: str) -> str:
    return f"there is no file `{name}` beside the program"


DATA_MADE = "an `extern.Data` comes only from `extern.data`"


def closed_message(handle: str) -> str:
    return f"the `{handle}` was given back to its library"


def handle_message(handle: str) -> str:
    return f"the handle `{handle}` must be a class without bases and with `...` as its body"


def made_message(handle: str) -> str:
    return f"a `{handle}` comes only from a function of its library"


def copy_message(handle: str) -> str:
    return f"a `{handle}` is not copied: its library would get it back twice"


def result_message(function: str) -> str:
    return f"the library gave `{function}` a length or a pointer that is none"


RAISES = ("ArithmeticError", "AssertionError", "EOFError", "IndexError", "KeyError", "LookupError", "MemoryError",
          "OverflowError", "RuntimeError", "TypeError", "ValueError", "ZeroDivisionError")


def raises_message(function: str, fallible: bool, raises: list[str]) -> str | None:
    """What is wrong with the classes of a declaration, or None."""
    if raises and not fallible:
        return f"`{function}` is not `fallible` but declares `raises`"
    other = next((r for r in raises if r not in RAISES), None)
    return None if other is None else f"`{function}` cannot raise `{other}` for its library; `raises` takes {', '.join(RAISES)}"


def silent_message(function: str) -> str:
    return f"the library of `{function}` failed without an error"


def last_error_name(library: str) -> str:
    return f"{library}_last_error"


def free_name(library: str) -> str:
    return f"{library}_free"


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
        self._pointer: typing.Any = None        # `ctypes.c_void_p`: a handle may go when nothing can be imported any more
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
                self._loaded, self._pointer = ctypes.CDLL(str(found)), ctypes.c_void_p
            return self._loaded

    def function[**P, R](self, symbol: str, *, fallible: bool = False,
                         raises: tuple[type[Exception], ...] = ()) -> Callable[[Callable[P, R]], Callable[P, R]]:
        """The decorator of a function without a body: a call runs the C function `symbol`."""
        return lambda declared: typing.cast("Callable[P, R]", _bind(self, symbol, declared, fallible, raises))


    def handle[C](self, *, release: str) -> Callable[[type[C]], type[C]]:
        """The decorator of a class that stands for an object of the library; the C function `release` takes it back."""
        return lambda declared: _handle(self, release, declared)


def _handle[C](lib: Library, release: str, declared: type[C]) -> type[C]:
    kind: typing.Any = declared
    if kind.__bases__ != (object,) or any(not (n.startswith("__") and n.endswith("__")) or n in ("__init__", "__slots__") for n in vars(kind)):
        raise TypeError(handle_message(kind.__name__))

    def one(self: typing.Any, protocol: typing.Any) -> typing.NoReturn:
        raise TypeError(copy_message(kind.__name__))

    def made(self: typing.Any, *args: typing.Any, **named: typing.Any) -> None:
        raise TypeError(made_message(kind.__name__))

    def back(self: typing.Any, *args: typing.Any) -> None:
        pointer = self.__dict__.pop("pointer", None)
        if pointer is not None:                         # (so the library is loaded: it made the pointer)
            function = lib._loaded[release]
            function.argtypes, function.restype = [lib._pointer], None
            with lib._calls:
                function(pointer)

    kind.__init__, kind.__del__, kind.__exit__, kind.__enter__ = made, back, back, lambda self: self
    kind.__reduce_ex__ = one                            # (`copy` and `pickle`)
    kind.__typedpython_library__ = lib.name
    return declared


def beside_message(name: str) -> str:
    return f"`{name}` is not the name of a file beside the program: one name, without a folder"


def is_beside(name: str) -> bool:
    return bool(name) and name not in (".", "..") and not any(c in name for c in "/\\:\0")


def beside(name: str) -> str:
    """The path of the file `name` in the folder of the file that calls this."""
    if not is_beside(name):
        raise ValueError(beside_message(name))
    return str(Path(sys._getframe(1).f_globals["__file__"]).resolve().parent / name)


class Data:
    """The bytes of a file of the program, for a function of a native library. Only `data` makes one."""

    __slots__ = ("_at", "_size")

    def __init__(self, *args: typing.Any, **named: typing.Any) -> None:
        raise TypeError(DATA_MADE)


_mapped: dict[Path, tuple[typing.Any, int, int]] = {}       # what is mapped stays: a library may keep the pointer
_mapping = threading.Lock()


def data(name: str) -> Data:
    """The bytes of the file `name` in the folder of the file that calls this."""
    if not is_beside(name):
        raise ValueError(beside_message(name))
    path = Path(sys._getframe(1).f_globals["__file__"]).resolve().parent / name
    with _mapping:
        if path not in _mapped:
            import ctypes
            import mmap

            try:
                with open(path, "rb") as f:
                    size = os.fstat(f.fileno()).st_size
                    held: typing.Any = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_COPY) if size else bytearray(1)
            except OSError:
                raise ValueError(no_data_message(name)) from None
            _mapped[path] = (held, ctypes.addressof(ctypes.c_char.from_buffer(held)), size)
        _, at, size = _mapped[path]
    made = object.__new__(Data)
    made._at, made._size = at, size
    return made


def library(name: str, *, thread_safe: bool = False) -> Library:
    return Library(name, thread_safe=thread_safe)


def _bind(lib: Library, symbol: str, declared: typing.Any, fallible: bool, raises: tuple[type[Exception], ...]) -> Callable[..., typing.Any]:
    name, code = declared.__name__, declared.__code__
    parameters = code.co_varnames[:code.co_argcount]
    if declared.__defaults__ or code.co_kwonlyargcount or code.co_posonlyargcount \
            or code.co_flags & (inspect.CO_VARARGS | inspect.CO_VARKEYWORDS):
        raise TypeError(plain_message(name))
    classes = {c.__name__: c for c in raises}
    why = raises_message(name, fallible, [n if getattr(builtins, n, None) is c else c.__qualname__ for n, c in classes.items()])
    if why is not None:
        raise TypeError(why)
    native: typing.Any = None
    free: typing.Any = None
    last_error: typing.Any = None
    kinds: list[typing.Any] = []

    def of_library(t: typing.Any) -> bool:
        return isinstance(t, type) and t.__dict__.get("__typedpython_library__") == lib.name

    def prepare() -> typing.Any:
        nonlocal native, free, last_error
        import ctypes

        hints = typing.get_type_hints(declared)
        types = [hints.get(p) for p in (*parameters, "return")]
        for i, t in enumerate(types):
            if t not in TYPES and not of_library(t) and not (t is type(None) and i == len(parameters)) \
                    and not (t is Data and i < len(parameters)):
                raise TypeError(type_message(name, t.__name__ if type(t) is type else str(t)))

        def of(wanted: str) -> typing.Any:
            try:
                return loaded[wanted]
            except AttributeError:
                raise ImportError(f"extern library '{lib.name}' has no symbol '{wanted}'") from None

        loaded = lib._load(code.co_filename)
        found = of(symbol)
        c: dict[typing.Any, typing.Any] = {int: ctypes.c_int64, float: ctypes.c_double, bool: ctypes.c_uint8}
        c |= {t: ctypes.c_void_p for t in types if of_library(t)}
        found.argtypes = [a for t in types[:-1] for a in ((c[t],) if t in c else (ctypes.c_void_p, ctypes.c_int64))]
        found.restype = ctypes.c_int32 if fallible else c.get(types[-1])
        if types[-1] in TYPES and types[-1] not in SCALARS:
            found.argtypes += [ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_int64)]
            free = of(free_name(lib.name))
            free.argtypes, free.restype = [ctypes.c_void_p], None
        elif fallible and types[-1] in c:
            found.argtypes += [ctypes.POINTER(c[types[-1]])]
        if fallible:
            last_error = of(last_error_name(lib.name))
            last_error.argtypes, last_error.restype = [ctypes.POINTER(ctypes.c_char_p)] * 2, ctypes.c_int32
        kinds[:] = types
        native = found
        return found

    def convert(value: typing.Any, kind: typing.Any, parameter: str) -> tuple[typing.Any, ...]:
        """The C arguments of `value`."""
        if kind is float:
            return (float(value),)
        if kind is int and not -2**63 <= value < 2**63:
            raise OverflowError(overflow_message(name, parameter))      # ctypes would cut it
        if kind in SCALARS:
            return (value,)
        import ctypes

        if kind is Data:
            return ctypes.c_void_p(value._at), value._size
        if kind not in TYPES:
            return (ctypes.c_void_p(value.pointer),)

        if kind is str or kind is bytes:
            data = value.encode() if kind is str else value
            return ctypes.cast(ctypes.c_char_p(data), ctypes.c_void_p), len(data)
        if kind == list[int]:
            for i, x in enumerate(value):
                if not -2**63 <= x < 2**63:
                    raise OverflowError(str(i).join(element_message(name, parameter)))
            items: typing.Any = (ctypes.c_int64 * len(value))(*value)
        else:
            items = (ctypes.c_double * len(value))(*value)
        return ctypes.cast(items, ctypes.c_void_p), len(items)          # (the pointer keeps `items` alive)

    def failed() -> typing.Any:
        """Raises the library's error of this thread."""
        import ctypes

        which, message = ctypes.c_char_p(), ctypes.c_char_p()
        if last_error(ctypes.byref(which), ctypes.byref(message)) != 0 or not which.value:
            raise RuntimeError(silent_message(name))
        text = message.value or b""
        for known, c in classes.items():
            if known.encode() == which.value:
                raise c(text.decode())
        raise RuntimeError((which.value + b": " + text).decode())

    def scalar(run: typing.Any, given: list[typing.Any], kind: typing.Any) -> typing.Any:
        """The call of a function that returns its result, or may fail and gives it through `out`."""
        if not fallible:
            return run(*given)
        import ctypes

        if kind is type(None):
            return None if run(*given) == 0 else failed()
        out = {int: ctypes.c_int64, float: ctypes.c_double, bool: ctypes.c_uint8}.get(kind, ctypes.c_void_p)()
        return out.value if run(*given, ctypes.byref(out)) == 0 else failed()

    def memory(run: typing.Any, given: list[typing.Any], kind: typing.Any) -> typing.Any:
        """The call of a function whose result is memory of the library: a copy, and the memory goes back."""
        import ctypes

        p, n = ctypes.c_void_p(), ctypes.c_int64()
        if run(*given, ctypes.byref(p), ctypes.byref(n)) and fallible:
            failed()
        try:
            if n.value < 0 or (not p.value and n.value):
                raise RuntimeError(result_message(name))
            if kind is str or kind is bytes:
                data = ctypes.string_at(p.value, n.value) if n.value else b""
                return data.decode() if kind is str else data
            c = ctypes.c_int64 if kind == list[int] else ctypes.c_double
            return list(ctypes.cast(p, ctypes.POINTER(c))[:n.value]) if n.value else []
        finally:
            if p.value:
                free(p)

    @functools.wraps(declared)
    def call(*args: typing.Any, **named: typing.Any) -> typing.Any:
        if named or len(args) != len(parameters):
            declared(*args, **named)            # a wrong call is the `TypeError` of any Python function
            args = (*args, *(named[p] for p in parameters[len(args):]))
        run = native or prepare()
        for v, k in zip(args, kinds):
            if k not in TYPES:
                if not isinstance(v, k):
                    raise TypeError(f"`{name}` takes a `{k.__name__}`, not {type(v).__name__}")
                if k is not Data and "pointer" not in v.__dict__:
                    raise ValueError(closed_message(k.__name__))
        given = [c for v, k, p in zip(args, kinds, parameters) for c in convert(v, k, p)]
        kind = kinds[-1]
        with lib._calls:
            result = (memory if kind in TYPES and kind not in SCALARS else scalar)(run, given, kind)
        if kind in TYPES or kind is type(None):
            return bool(result) if kind is bool else result
        if not result:
            raise RuntimeError(result_message(name))
        made = object.__new__(kind)
        made.pointer = result
        return made

    return call

