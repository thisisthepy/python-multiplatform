"""TypedPython, static checking for the Python code of a PythonMultiplatform project.

See docs/design/typedpython.md. This package is the soundness gate (§4.2).
"""


def realtime[T](fn: T, /) -> T:
    """#587: marks a function whose call tree is checked for pauses it could avoid (no heap allocation but a scope region
    or a virtual object, no cyclic-capable class, no interpreter call; in the default mode no CPython object either):
    `aot/realtime`, `pipeline`. In CPython it is the identity. The name is the issue's example, an agent proposal, not owner-confirmed."""
    return fn
