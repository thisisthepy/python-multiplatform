"""`run_spec`: one spec in a child process that the parent can kill (SPEC N-18, #736)."""
import json
import os
import queue
import random
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field

from typedpython.spec.core import Spec

_BOOT = "import sys, json\nj = json.loads(sys.argv[1])\nsys.path[:0] = j['sys_path']\n" \
        "from typedpython.spec import child\nchild.main(j)"
_LOAD_LIMIT = 60.0


@dataclass(frozen=True)
class Result:
    id: str
    status: str  # tested, kept (an earlier pass, not run), violated, unwritten, no-value, timeout, error
    tries: int
    seed: int
    arguments: dict[str, str]
    error: str | None
    choices: list[int]
    detail: str
    seen: dict | None = field(default=None, compare=False)  # what the child showed at the end: {"files": [...], "audit": [...]}


def _kill(proc: subprocess.Popen) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        pass
    proc.wait()


def run_spec(spec: Spec, *, seed: int | None = None, count: int = 200, timeout: float = 10.0,
             replay: list[int] | None = None) -> Result:
    """`timeout` is per value: a value whose run gives no answer for that long is killed and reported with the value."""
    if seed is None:
        seed = random.SystemRandom().randrange(2**32)

    def result(status, tries=0, arguments=None, error=None, choices=None, detail="", seen=None):
        return Result(spec.id, status, tries, seed, arguments or {}, error, choices or [], detail, seen)

    if spec.unwritten:
        return result("unwritten")
    job = {"path": spec.path, "module": spec.module, "qualname": spec.function.__qualname__, "seed": seed,
           "count": count, "replay": replay, "sys_path": [p for p in sys.path if p]}
    env = {k: v for k, v in os.environ.items() if k != "PYTHONOPTIMIZE"}
    env.setdefault("PYTHONHASHSEED", "0")
    cmd = [sys.executable] + (["-B"] if sys.dont_write_bytecode else []) + ["-c", _BOOT, json.dumps(job)]
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, env=env, text=True,
                            encoding="utf-8", start_new_session=(os.name == "posix"))
    lines: queue.Queue = queue.Queue()

    def read() -> None:
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=read, daemon=True).start()
    tries, current, found, done = 0, {}, None, None
    started = False
    while True:
        limit = timeout if started else max(timeout, _LOAD_LIMIT)
        try:
            line = lines.get(timeout=limit)
        except queue.Empty:
            _kill(proc)
            if found is not None:
                return result("violated", found["t"], found["a"], found["e"], found["c"],
                              f"shrinking stopped: a rerun gave no answer in {timeout:g} s, so this is not the smallest")
            return result("timeout", tries, current.get("a"), None, current.get("c"),
                          f"no answer in {timeout:g} s for this value")
        if line is None:
            break
        message = json.loads(line)
        if message["k"] == "b":
            started, current = True, message
            tries += found is None
        elif message["k"] == "found":
            found = message
        elif message["k"] == "best":
            found = {**found, **message}
        elif message["k"] == "done":
            done = message
            break
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        _kill(proc)
    if done is None:
        code = proc.wait()
        if found is not None:
            return result("violated", found["t"], found["a"], found["e"], found["c"],
                          f"the child ended with code {code} while shrinking, so this is not the smallest")
        return result("error", tries, current.get("a"), None, current.get("c"),
                      f"the child process ended with code {code} while trying this value")
    return result(done["status"], done["tries"], done["arguments"], done["error"], done["choices"], done["detail"],
                  done.get("seen"))
