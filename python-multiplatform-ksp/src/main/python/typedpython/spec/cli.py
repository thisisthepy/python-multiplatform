"""`typedpython spec [paths] [ID ...] [--seed N] [--count N] [--timeout S] [--value CHOICES] [--rerun] [--update]
[--against REF]` (SPEC N-18, #736)."""
import os
import random
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path

from typedpython.spec import kept, registry
from typedpython.spec.collect import SpecError, _files, collect
from typedpython.spec.run import Result, run_spec

OK, FAILED, USAGE = 0, 1, 2
_LABELS = {"tested": "tested only", "kept": "kept", "violated": "VIOLATED", "unwritten": "not written",
           "no-value": "no value meets the assumptions", "timeout": "timeout", "error": "error"}


def _shown(path: str) -> str:
    try:
        rel = os.path.relpath(path)
    except ValueError:
        return path
    return rel if not rel.startswith("..") else path


def replay_command(spec, result: Result) -> str:
    return f"typedpython spec {shlex.quote(_shown(spec.path))} {spec.id} --value {','.join(map(str, result.choices))}"


def format_result(spec, result: Result, width: int = 0, notes=()) -> list[str]:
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
    elif result.status == "kept":
        lines.append(f"{pad}{result.detail}; seed {result.seed}, count {result.tries}")
    elif result.status in ("no-value", "error"):
        lines.append(f"{pad}{result.detail}")
        if result.arguments:
            lines += [f"{pad}{name} = {text}" for name, text in result.arguments.items()]
    return lines + [f"{pad}{n}" for n in notes]


@dataclass
class Session:
    specs: list
    replay: list[int] | None
    seed: int
    store: kept.Store
    problems: list[str]


def prepare(args) -> "Session | int":
    """What `typedpython spec` and `typedpython spec --compiled` share: the specs asked for, the replay, the seed, the kept
    results and the checks of specs.toml. An int is the exit code of a command that ended here."""
    paths = [t for t in args.targets if Path(t).exists()]
    ids = [t for t in args.targets if not Path(t).exists()]
    try:
        looked = _files(paths or ["."])
        specs = collect(paths or ["."])
    except SpecError as e:
        print(f"typedpython: {e}", file=sys.stderr)
        return USAGE
    root = kept.find_root(paths[0] if paths else ".")
    if getattr(args, "update", False):
        try:
            print("\n".join(f"  {registry.NAME}: {n}" for n in registry.update(root, specs)))
        except registry.BadList as e:
            print(f"  {registry.NAME}: cannot be read: {e}")
            return FAILED
        return OK
    unknown = [i for i in ids if i not in {s.id for s in specs}]
    if unknown:
        print(f"typedpython: no spec with id {', '.join(unknown)} (and no such file)", file=sys.stderr)
        return USAGE
    try:
        problems = registry.check(root, specs, looked, getattr(args, "against", None)) or []
    except registry.AgainstError as e:
        print(f"typedpython: {e}", file=sys.stderr)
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
    for p in problems:
        print(f"  {registry.NAME}: {p}")
    return Session(specs, replay, seed, kept.Store(root, rerun=getattr(args, "rerun", False)), problems)


def run_one(session: Session, s, args) -> tuple[Result, "kept.Plan | None"]:
    """A kept result, or the result of running the spec (and a pass is kept). A replay of one example neither reads nor
    writes kept results."""
    if s.unwritten or session.replay is not None:
        return run_spec(s, seed=session.seed, count=args.count, timeout=args.timeout, replay=session.replay), None
    plan = session.store.plan(s)
    hit = session.store.answer(plan, args.count, args.seed is not None)
    if hit is not None:
        return hit, plan
    result = run_spec(s, seed=session.seed, count=args.count, timeout=args.timeout)
    session.store.record(plan, result, args.count)
    return result, plan


def notes(session: Session, plan: "kept.Plan | None", result: Result) -> list[str]:
    """The lines under a result: why the spec always runs, or when a violated spec last held and what changed since."""
    if plan is None:
        return []
    if result.status == "tested" and plan.always:
        return [f"always runs: {plan.always}"]
    if result.status in ("violated", "compiler-differs"):
        held = session.store.last_held(plan)
        return [held] if held else []
    return []


def finish(session: Session, counts: dict, labels: dict, failing) -> int:
    summary = ", ".join(f"{n} {labels.get(k, k)}" for k, n in counts.items())
    total = sum(counts.values())
    bad = f"; {len(session.problems)} error{'' if len(session.problems) == 1 else 's'} in {registry.NAME}" if session.problems else ""
    print(f"  {total} spec{'' if total == 1 else 's'}: {summary}; seed {session.seed}{bad}")
    return FAILED if session.problems or any(counts.get(k) for k in failing) else OK


def run(args) -> int:
    session = prepare(args)
    if isinstance(session, int):
        return session
    counts: dict[str, int] = {}
    width = max((len(s.id) for s in session.specs), default=0)
    for s in session.specs:
        result, plan = run_one(session, s, args)
        counts[result.status] = counts.get(result.status, 0) + 1
        print("\n".join(format_result(s, result, width, notes(session, plan, result))), flush=True)
    return finish(session, counts, _LABELS, ("violated", "timeout", "error"))
