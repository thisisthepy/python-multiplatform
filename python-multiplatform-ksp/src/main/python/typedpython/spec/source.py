"""Imports of the project's own modules from their source, never from bytecode (SPEC N-18 stage 2, #736).

CPython takes a `.pyc` whose recorded size and modification time, in whole seconds, are those of the source. A file edited
within that second to another text of the same length therefore runs its old code, and a pass of that code would be kept
for the new text. The standard library and installed packages keep their bytecode.
"""
import contextlib
import importlib.machinery
import importlib.util
import os
import sys
import sysconfig


class Loader(importlib.machinery.SourceFileLoader):
    def path_stats(self, path):
        raise OSError("not from bytecode")          # `get_code` then compiles the source, and writes no bytecode


def _installed() -> tuple[str, ...]:
    paths = {sysconfig.get_path(name) for name in ("stdlib", "platstdlib", "purelib", "platlib")}
    paths.add(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))       # the package `typedpython`
    return tuple(os.path.join(os.path.realpath(p), "") for p in paths if p)


class _Finder:
    def __init__(self):
        self.installed = _installed()

    def find_spec(self, name, path=None, target=None):
        spec = importlib.machinery.PathFinder.find_spec(name, path, target)
        if spec is not None and type(spec.loader) is importlib.machinery.SourceFileLoader \
                and not os.path.realpath(spec.loader.path).startswith(self.installed):
            spec.loader = Loader(spec.loader.name, spec.loader.path)
            spec.cached = None
        return spec


def install() -> _Finder:
    """In front of the finder of files only: builtin and frozen modules, and finders others put first, stay before it."""
    finder = _Finder()
    at = sys.meta_path.index(importlib.machinery.PathFinder) if importlib.machinery.PathFinder in sys.meta_path else len(sys.meta_path)
    sys.meta_path.insert(at, finder)
    return finder


@contextlib.contextmanager
def from_source():
    finder = install()
    try:
        yield
    finally:
        if finder in sys.meta_path:
            sys.meta_path.remove(finder)
