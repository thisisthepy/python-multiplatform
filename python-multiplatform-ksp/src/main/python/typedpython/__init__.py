"""TypedPython, static checking for the Python code of a PythonMultiplatform project.

See docs/design/typedpython.md. This package is the soundness gate (§4.2).
"""


def realtime(fn):
    """#587: marks a function whose call tree the AOT mode checks for pauses it could avoid (no heap allocation but a
    scope region or a virtual object, no cyclic-capable class, no interpreter call): `aot/realtime`. In CPython it is
    the identity. The name is the issue's example, an agent proposal, not owner-confirmed."""
    return fn
