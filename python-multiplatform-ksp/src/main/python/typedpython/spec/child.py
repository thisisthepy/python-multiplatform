"""The child process of `run_spec`: loads the spec's module, explores, and reports to the parent on a pipe.

Protocol: one JSON object per line on the original standard output (fd 1 is then redirected to fd 2, so a `print` in a
spec cannot break it). The parent kills this process from outside when it stops answering.
"""
import importlib
import json
import os
import sys
import traceback
import types


def _load(job: dict):
    path, name = os.path.abspath(job["path"]), job["module"]
    sys.path.insert(0, os.path.dirname(path))
    module = None
    try:
        m = importlib.import_module(name)
        if getattr(m, "__file__", None) and os.path.samefile(m.__file__, path):
            module = m
    except Exception:
        pass
    if module is None:
        sys.modules.pop(name, None)
        module = types.ModuleType(name)
        module.__file__ = path
        sys.modules[name] = module
        with open(path, "rb") as f:
            source = f.read()
        exec(compile(source, path, "exec", dont_inherit=True, optimize=0), module.__dict__)
    function = module
    for part in job["qualname"].split("."):
        if part == "<locals>":
            raise LookupError(f"{job['qualname']} is not at module level")
        function = getattr(function, part)
    return function


def main(job: dict) -> None:
    proto = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)

    def send(message: dict) -> None:
        proto.write(json.dumps(message) + "\n")
        proto.flush()

    from typedpython.spec.engine import explore
    from typedpython.spec.values import SpecTypeError

    status = {"k": "done", "status": "error", "tries": 0, "choices": [], "arguments": {}, "error": None, "detail": ""}
    try:
        if sys.flags.optimize:
            raise RuntimeError("the child runs with optimisation; asserts would be removed")
        function = _load(job)
        out = explore(function, seed=job["seed"], count=job["count"], replay=job["replay"], emit=send)
        status.update(status=out.status, tries=out.tries, choices=out.choices, arguments=out.arguments,
                      error=out.error, detail=out.detail)
    except Exception as e:
        cause = str(e) if isinstance(e, (SpecTypeError, LookupError)) else "".join(traceback.format_exception(e)[-3:])
        status["detail"] = f"the tool or the type failed: {cause.strip()}"
    send(status)
    proto.close()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)
