"""`typedpython spec [paths] [ID ...] [--seed N] [--count N] [--timeout S] [--value CHOICES]` (SPEC N-18, #736)."""
import os
import random
import shlex
import sys
from pathlib import Path

from typedpython.spec.collect import SpecError, collect
from typedpython.spec.run import Result, run_spec

OK, FAILED, USAGE = 0, 1, 2
_LABELS = {"tested": "tested only", "violated": "VIOLATED", "unwritten": "not written",
           "no-value": "no value meets the assumptions", "timeout": "timeout", "error": "error"}


def _shown(path: str) -> str:
    try:
        rel = os.path.relpath(path)
    except ValueError:
        return path
    return rel if not rel.startswith("..") else path


def replay_command(spec, result: Result) -> str:
    return f"typedpython spec {shlex.quote(_shown(spec.path))} {spec.id} --value {','.join(map(str, result.choices))}"


def format_result(spec, result: Result, width: int = 0) -> list[str]:
    head = f"  {spec.id:<{width}}  {_LABELS[result.status]:<16} {spec.sentence}"
    pad = " " * (width + 4)
    lines = [head]
    if result.status == "violated":
        lines += [f"{pad}{name} = {text}" for name, text in result.arguments.items()]
        lines += [f"{pad}error: {result.error}", f"{pad}seed: {result.seed}",
                  f"{pad}replay: {replay_command(spec, result)}"]
        if "shrink" in result.detail and "shrunk in" not in result.detail:
            lines.append(f"{pad}note: {result.detail}")
    elif result.status == "timeout":
        lines += [f"{pad}{name} = {text}" for name, text in result.arguments.items()]
        lines += [f"{pad}{result.detail}", f"{pad}replay: {replay_command(spec, result)}"]
    elif result.status == "tested":
        lines.append(f"{pad}{result.detail}; seed {result.seed}")
    elif result.status in ("no-value", "error"):
        lines.append(f"{pad}{result.detail}")
        if result.arguments:
            lines += [f"{pad}{name} = {text}" for name, text in result.arguments.items()]
    return lines


def run(args) -> int:
    paths = [t for t in args.targets if Path(t).exists()]
    ids = [t for t in args.targets if not Path(t).exists()]
    try:
        specs = collect(paths or ["."])
    except SpecError as e:
        print(f"typedpython: {e}", file=sys.stderr)
        return USAGE
    unknown = [i for i in ids if i not in {s.id for s in specs}]
    if unknown:
        print(f"typedpython: no spec with id {', '.join(unknown)} (and no such file)", file=sys.stderr)
        return USAGE
    if ids:
        specs = [s for s in specs if s.id in ids]
    replay = None
    if args.value is not None:
        try:
            replay = [int(x) for x in args.value.split(",") if x.strip()]
        except ValueError:
            print("typedpython: --value takes a comma separated list of integers", file=sys.stderr)
            return USAGE
        if len(specs) != 1:
            print("typedpython: --value needs exactly one spec id", file=sys.stderr)
            return USAGE
    if args.count < 1 or args.timeout <= 0:
        print("typedpython: --count must be at least 1 and --timeout above 0", file=sys.stderr)
        return USAGE
    seed = args.seed if args.seed is not None else random.SystemRandom().randrange(2**32)
    counts: dict[str, int] = {}
    width = max((len(s.id) for s in specs), default=0)
    for s in specs:
        result = run_spec(s, seed=seed, count=args.count, timeout=args.timeout, replay=replay)
        counts[result.status] = counts.get(result.status, 0) + 1
        print("\n".join(format_result(s, result, width)), flush=True)
    summary = ", ".join(f"{n} {_LABELS[k]}" for k, n in counts.items())
    print(f"  {len(specs)} spec{'' if len(specs) == 1 else 's'}: {summary}; seed {seed}")
    return FAILED if any(counts.get(k) for k in ("violated", "timeout", "error")) else OK
