#!/usr/bin/env python3
"""The AOT mode's time on a quiet machine and its thread scaling (#443 item 5, design typedpython-aot.md section 9).

    python3 benchmarks/typedpython/quiet_aot.py build --typedpython python-multiplatform-ksp/src/main/python \
        --typedpython-python python-multiplatform-ksp/.venv/bin/python
    python3 benchmarks/typedpython/quiet_aot.py measure --python python-multiplatform-ksp/.venv/bin/python --write

`build` needs Cargo and Clang and may run at any time; `measure` only runs what `build` left, so the quiet window is spent on
measuring. Both columns of a pair run one after the other and the order alternates, as run.py's `interleaved`. Every program has
to print the same text in all columns. Recorded per program: median wall time, CPU time and peak RSS, the median of the pairs'
AOT / Rust ratios, and CPython once in three rounds. Scaling: py/thread_scaling.py at 1, 2, 4 and 8 threads, the speedup against the same
column's one thread.

`measure` refuses to start when the 1-minute load average is 1.0 or more (`--force` runs anyway, and the record says so).
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import platform
import shutil
import socket
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import run  # noqa: E402

LOAD_MAX = 1.0
OUT = run.TP_BUILD / "quiet-aot"
# large enough that a run of the faster column is far above the time a process takes to start
PROGRAMS = {
    "nbody": ("nbody", "5000000"), "spectral-norm": ("spectral_norm", "3000"), "fannkuch-redux": ("fannkuch", "11"),
    "binary-trees": ("binary_trees", "18"), "wordfreq": ("wordfreq", "5000000"), "lru-cache": ("lru_cache", "5000000"),
}
SCALING = ("thread_scaling", "20000")
THREADS = (1, 2, 4, 8)


def build(args: argparse.Namespace) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    bins = [p for p, _ in (*PROGRAMS.values(), SCALING)]
    cargo = os.environ.get("CARGO") or shutil.which("cargo") or run.CARGO
    run.run_checked([cargo, "build", "--release", "--quiet", *[x for b in bins for x in ("--bin", b)]], cwd=ROOT / "rust",
                    env=dict(os.environ, CARGO_TARGET_DIR=str(run.TARGET)))
    env = dict(os.environ, PYTHONPATH=str(Path(args.typedpython).resolve()))
    for b in bins:
        shutil.copy2(run.TARGET / "release" / b, OUT / f"{b}-rust")
        run.run_checked([args.typedpython_python, "-m", "typedpython", "aot-build", str(ROOT / "py" / f"{b}.py"), "-o",
                         str(OUT / f"{b}-aot"), *run.AOT_FLAGS.get(f"{b}.py", ())], env=env)
    (OUT / "meta.json").write_text(json.dumps({"commit": run.source_commit(),
                                               **run.collect_aot_metadata(args.typedpython_python)}, indent=2))
    print(f"built {len(bins)} programs in {OUT}")
    return 0


def once(cmd: list[str]) -> dict[str, object]:
    r = run.run_once_with_usage(cmd)
    if r["returncode"] != 0:
        raise SystemExit(f"{cmd}: exit {r['returncode']}\n{r['stderr']}")
    return r


def summary(runs: list[dict[str, object]]) -> dict[str, float]:
    return {k: statistics.median(float(r[k]) for r in runs) for k in ("wall_s", "cpu_s", "max_rss_bytes")}  # type: ignore[arg-type]


def program(prog: str, argv: list[str], rounds: int, python: str | None) -> dict[str, object]:
    cols: dict[str, list[dict[str, object]]] = {"aot": [], "rust": [], "cpython": []}
    loads = []
    for col in ("aot", "rust"):                 # the first start of a new file is slow on macOS: not counted
        once([str(OUT / f"{prog}-{col}"), *argv])
    for i in range(rounds):
        loads.append(os.getloadavg()[0])
        for col in ("aot", "rust") if i % 2 == 0 else ("rust", "aot"):
            cols[col].append(once([str(OUT / f"{prog}-{col}"), *argv]))
        if python is not None and i % 3 == 0:
            cols["cpython"].append(once([python, str(ROOT / "py" / f"{prog}.py"), *argv]))
    if len({str(r["stdout"]) for runs in cols.values() for r in runs}) != 1:
        raise SystemExit(f"{prog}: OUTPUTS DIFFER")
    ratios = [float(a["wall_s"]) / float(b["wall_s"]) for a, b in zip(cols["aot"], cols["rust"])]      # type: ignore[arg-type]
    return {"argv": argv, "rounds": rounds, "loads": loads, "ratio_median": statistics.median(ratios), "ratio_min": min(ratios),
            "ratio_max": max(ratios), **{c: summary(r) for c, r in cols.items() if r}}


def measure(args: argparse.Namespace) -> int:
    start = os.getloadavg()
    if start[0] >= LOAD_MAX and not args.force:
        print(f"load {start[0]:.2f} is not below {LOAD_MAX}: not started (--force records it anyway)")
        return 2
    if not (OUT / "meta.json").is_file():
        print("nothing is built: run `quiet_aot.py build` first")
        return 2
    out: dict[str, object] = {"date": datetime.datetime.now().isoformat(timespec="seconds"), "host": socket.gethostname(),
                              "machine": platform.platform(), "cpus": os.cpu_count(), "quiet": start[0] < LOAD_MAX,
                              "load_start": start, "built": json.loads((OUT / "meta.json").read_text())}
    programs: dict[str, dict] = {}
    print("| Benchmark | Size | AOT | Rust | CPython | AOT / Rust (min to max) | AOT RSS | Rust RSS |\n|---|---|---|---|---|---|---|---|")
    for name, (prog, size) in PROGRAMS.items():
        python = args.python if args.cpython else None
        r = programs[name] = program(prog, [args.size.get(name, size)], args.rounds, python)
        cp = f"{r['cpython']['wall_s']:.2f} s" if "cpython" in r else "not run"
        print(f"| `{name}` | {r['argv'][0]} | {r['aot']['wall_s']:.3f} s | {r['rust']['wall_s']:.3f} s | {cp} | {r['ratio_median']:.2f}x "
              f"({r['ratio_min']:.2f} to {r['ratio_max']:.2f}) | {r['aot']['max_rss_bytes'] / 1024:,.0f} KiB | "
              f"{r['rust']['max_rss_bytes'] / 1024:,.0f} KiB |", flush=True)
    scaling: dict[str, dict] = {}
    print("\n| Threads | AOT | speedup | Rust | speedup |\n|---|---|---|---|---|")
    for t in THREADS:
        r = scaling[str(t)] = program(SCALING[0], [args.size.get("thread-scaling", SCALING[1]), str(t)], args.rounds, None)
        up = {c: scaling["1"][c]["wall_s"] / r[c]["wall_s"] for c in ("aot", "rust")}
        r["speedup"] = up
        print(f"| {t} | {r['aot']['wall_s']:.3f} s | {up['aot']:.2f}x | {r['rust']['wall_s']:.3f} s | {up['rust']:.2f}x |", flush=True)
    out.update(programs=programs, thread_scaling=scaling, load_end=os.getloadavg())
    if args.write:
        path = ROOT / "results" / f"{datetime.date.today().isoformat()}-{socket.gethostname()}-aot-quiet.json"
        path.write_text(json.dumps(out, indent=2) + "\n")
        print(f"\nwrote {path}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="what", required=True)
    b = sub.add_parser("build")
    b.add_argument("--typedpython", required=True, metavar="DIR")
    b.add_argument("--typedpython-python", default=sys.executable)
    m = sub.add_parser("measure")
    m.add_argument("--python", default=sys.executable, help="the CPython column")
    m.add_argument("--no-cpython", dest="cpython", action="store_false")
    m.add_argument("--rounds", type=int, default=7)
    m.add_argument("--size", action="append", default=[], metavar="NAME=N")
    m.add_argument("--force", action="store_true")
    m.add_argument("--write", action="store_true")
    args = ap.parse_args()
    if args.what == "build":
        return build(args)
    args.size = dict(s.split("=", 1) for s in args.size)
    return measure(args)


if __name__ == "__main__":
    raise SystemExit(main())
