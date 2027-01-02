#!/usr/bin/env python3
"""Runs the Maven Central uploads, one repository after the other (see CENTRAL_TRAIN.md).

The first train is packpack, toolchain and pmp. The Compose forks, core and plugin, are the Compose train:
`run --execute` and `watch --execute` take them only with --compose, and `run` makes no tag while COMPOSE_DAY is
None. The owner uploads them once everything else is finished (2027-01-02); the day is set then, in a pull request.

  central_train.py status             what every step's branch, tag and Maven Central hold now
  central_train.py run <step>         prints what the step would do; changes nothing
  central_train.py run <step> --execute   makes the tag and follows its run
  central_train.py watch <step> [--execute]   follows the run of a tag that exists; with --execute
                                      restarts jobs that no runner picked up
  central_train.py verify <step>      downloads the step's files from repo1.maven.org

Needs `gh`, logged in with write access. Exit codes: 0 done, 1 a check failed or a run failed,
2 usage, 3 stopped because a person has to act (approval in GitHub, or Central's monthly limit).

Two rules it never breaks: it makes no tag before its train's day (NOT_BEFORE, COMPOSE_DAY), and it never restarts a job that ran.
An upload job that ran has left a deployment in the Central Portal, and a second run would make
another one.
"""
import argparse
import datetime
import hashlib
import json
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

REPO1 = "https://repo1.maven.org/maven2"
NOT_BEFORE = datetime.datetime(2027, 1, 1, tzinfo=datetime.timezone.utc)
COMPOSE_DAY = None  # a datetime in UTC, once the owner has named the day
NO_RUNNER = "not acquired by Runner"
MAX_RESTARTS = 8
POLL = 120
G = "org.thisisthepy"
C = G + ".compose"

# In upload order. `version` reads the version from the branch's gradle.properties.
STEPS = {
    "packpack": dict(
        repo="thisisthepy/pypackpack", branch="main", workflow="publish-maven.yml", tag="packpack-v{}",
        version=lambda p: p["packpackVersion"], needs=[],
        roots=[f"{G}.python.multiplatform:packpack"]),
    "toolchain": dict(
        repo="thisisthepy/toolchain", branch="main", workflow="publish-gradle-plugin.yml", tag="v{}",
        version=lambda p: p["toolchainVersion"], needs=["packpack"],
        roots=[f"{G}.python.multiplatform:toolchain",
               f"{G}.python.multiplatform:{G}.python.multiplatform.gradle.plugin"]),
    "pmp": dict(
        repo="thisisthepy/python-multiplatform", branch="main", workflow="maven-central.yml", tag="v{}",
        version=lambda p: "-".join(filter(None, (p["pythonVersion"], p["libraryVersionSuffix"]))), needs=[],
        roots=[f"{G}:python-multiplatform", f"{G}:python-multiplatform-ksp", f"{G}:python-multiplatform-compose",
               f"{G}:python-multiplatform-gradle-plugin", f"{G}:python-multiplatform-wasm-runtime",
               f"{G}.python.multiplatform.bindings:{G}.python.multiplatform.bindings.gradle.plugin"]),
    # A pushed tag starts this workflow as USER_MANAGED, which waits for a person in the Portal. So the
    # pushed run is cancelled, before its upload (which waits for an approval), and started as AUTOMATIC.
    "core": dict(
        repo="thisisthepy/compose-multiplatform-core-extended", branch="extended", workflow="extended-publish.yml",
        tag="v{}", version=lambda p: p["jetbrains.publication.version.COMPOSE"], needs=[], merge_commit=True,
        dispatch=True, cancel_pushed=True, compose=True,
        roots=[f"{C}.runtime:runtime", f"{C}.ui:ui", f"{C}.foundation:foundation", f"{C}.material:material",
               f"{C}.material:material-icons-core", f"{C}.material3:material3", f"{C}.desktop:desktop",
               f"{C}.skiko:skiko", f"{C}.skiko:skiko-awt", f"{C}.window:common", f"{C}.window:scene",
               f"{C}.window:native-macos", f"{C}.window:native-linux", f"{C}.window:native-windows",
               f"{C}.designsystem:designsystem", f"{C}.designsystem:designsystem-material3"]),
    "plugin": dict(
        repo="thisisthepy/compose-multiplatform-extended", branch="extended", workflow="extended-publish.yml",
        tag="v{}", version=lambda p: p["deploy.version"], properties="gradle-plugins/gradle.properties",
        needs=["core"], merge_commit=True, dispatch=True, compose=True,
        roots=[f"{C}:compose-gradle-plugin", f"{C}:{C}.gradle.plugin"]),
}


class Stop(Exception):
    """The train stops here. `code` is the exit code."""

    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


def gh(*args, ok=False):
    result = subprocess.run(["gh", *args], capture_output=True, text=True)
    if result.returncode != 0:
        if ok:
            return None
        raise Stop(f"gh {' '.join(args[:4])}: {result.stderr.strip()}")
    return result.stdout


def api(path, ok=False):
    out = gh("api", path, ok=ok)
    return None if out is None else json.loads(out)


def curl(path, *options):
    """ (HTTP status, body) of a path on repo1. curl, because a Python on macOS can lack the certificates. """
    result = subprocess.run(["curl", "-sS", "--retry", "4", "--max-time", "60", "-w", "\n%{http_code}", *options,
                             f"{REPO1}/{path}"], capture_output=True)
    if result.returncode != 0:
        raise Stop(f"{REPO1}/{path}: {result.stderr.decode(errors='replace').strip()}")
    body, _, code = result.stdout.rpartition(b"\n")
    if code not in (b"200", b"404"):
        raise Stop(f"{REPO1}/{path}: HTTP {code.decode()}")
    return int(code), body


def fetch(path):
    """ The bytes of a path on repo1, or None where it is not there. Any other answer is an error, not an absence. """
    code, body = curl(path)
    return body if code == 200 else None


def now():
    return datetime.datetime.now(datetime.timezone.utc)


# --- what a step stands on ----------------------------------------------------------------------

def read_properties(text):
    return dict(re.findall(r"^([\w.]+)=(.*?)[ \t]*$", text, flags=re.M))


def head(step):
    """ (commit, version, parents) of the step's branch. """
    commit = api(f"repos/{step['repo']}/commits/{step['branch']}")
    text = gh("api", "-H", "Accept: application/vnd.github.raw",
              f"repos/{step['repo']}/contents/{step.get('properties', 'gradle.properties')}?ref={commit['sha']}")
    return commit["sha"], step["version"](read_properties(text)), len(commit["parents"])


def tag_commit(step, tag):
    ref = api(f"repos/{step['repo']}/git/ref/tags/{tag}", ok=True)
    if ref is None:
        return None
    if ref["object"]["type"] == "tag":
        return api(f"repos/{step['repo']}/git/tags/{ref['object']['sha']}")["object"]["sha"]
    return ref["object"]["sha"]


def file_path(coordinate, version, extension):
    group, artifact = coordinate.split(":")
    return f"{group.replace('.', '/')}/{artifact}/{version}/{artifact}-{version}.{extension}"


def on_central(step, version):
    """ The roots of the step that repo1 has. """
    with ThreadPoolExecutor(8) as pool:
        there = pool.map(lambda root: fetch(file_path(root, version, "pom")) is not None, step["roots"])
        return [root for root, found in zip(step["roots"], there) if found]


def problems(name, version, parents):
    step, found = STEPS[name], []
    if step.get("merge_commit") and parents != 2:
        found.append(f"the head of {step['branch']} is not a merge commit, and the workflow refuses such a tag")
    if "rc" in version or "alpha" in version or "-dev" in version:
        found.append(f"{version} is not the version planned for this upload: merge the version pull request first")
    there = on_central(step, version)
    if there:
        found.append(f"{len(there)} of {len(step['roots'])} coordinates are at {version} on Maven Central already")
    for other in step["needs"]:
        _, needed, _ = head(STEPS[other])
        missing = set(STEPS[other]["roots"]) - set(on_central(STEPS[other], needed))
        if missing:
            found.append(f"{other} {needed} is not on Maven Central yet ({len(missing)} missing)")
    return found


# --- the run ------------------------------------------------------------------------------------

def runs_of(step, tag, event):
    runs = api(f"repos/{step['repo']}/actions/workflows/{step['workflow']}/runs?event={event}&per_page=20")["workflow_runs"]
    if event == "push":
        runs = [run for run in runs if run["head_branch"] == tag]
    return runs


def wait_for_run(step, tag, event, since):
    for _ in range(30):
        for run in runs_of(step, tag, event):
            if run["created_at"] >= since:
                return run["id"]
        time.sleep(10)
    raise Stop(f"no {event} run of {step['workflow']} started; look at https://github.com/{step['repo']}/actions")


def never_ran(step, job):
    """ Whether GitHub gave the job no runner: then nothing of it ran, and it can be started again. """
    if job["conclusion"] not in ("cancelled", "failure") or job["runner_name"] or job["steps"]:
        return False
    notes = api(f"repos/{step['repo']}/check-runs/{job['id']}/annotations")
    return any(NO_RUNNER in (note["message"] or "") for note in notes)


def watch(step, run_id, execute):
    url, restarts, said = f"https://github.com/{step['repo']}/actions/runs/{run_id}", 0, None
    print(f"following {url}")
    while True:
        run = api(f"repos/{step['repo']}/actions/runs/{run_id}")
        if run["status"] == "waiting" and said != "waiting":
            print(f"WAITING FOR APPROVAL: the bundle is ready. Open {url}, Review deployments, maven-central, Approve.", flush=True)
        elif run["status"] != said:
            print(f"{now():%H:%M} UTC {run['status']}", flush=True)
        said = run["status"]
        if run["status"] != "completed":
            time.sleep(POLL)
            continue
        if run["conclusion"] == "success":
            return
        jobs = api(f"repos/{step['repo']}/actions/runs/{run_id}/jobs?per_page=100")["jobs"]
        bad = [job for job in jobs if job["conclusion"] not in ("success", "skipped")]
        idle = [job for job in bad if never_ran(step, job)]
        if bad and len(idle) == len(bad):
            names = ", ".join(job["name"] for job in idle)
            if not execute:
                raise Stop(f"no runner picked up: {names}. `watch <step> --execute` starts them again.")
            if restarts == MAX_RESTARTS:
                raise Stop(f"no runner picked up {names} in {MAX_RESTARTS} restarts; try again later with watch")
            restarts += 1
            print(f"no runner picked up: {names}. Restart {restarts} of {MAX_RESTARTS}.", flush=True)
            # Everything that failed never ran, so this starts those jobs and the ones that wait for them.
            gh("run", "rerun", str(run_id), "-R", step["repo"], "--failed")
            time.sleep(POLL)
            continue
        uploaded = [job for job in bad if "Upload to the Central Portal" in job["name"]]
        if uploaded:
            raise Stop(f"THE UPLOAD FAILED ({url}). Do not start it again: read the job's log and the deployment at "
                       "https://central.sonatype.com/publishing/deployments first. If it names the monthly limit, "
                       "stop the whole train here (CENTRAL_TRAIN.md, 'When Central's limit stops it').", 3)
        raise Stop(f"failed before the upload, nothing is on Central: {', '.join(job['name'] for job in bad)} ({url})")


# --- the commands -------------------------------------------------------------------------------

def run_step(name, execute):
    step = STEPS[name]
    commit, version, parents = head(step)
    tag = step["tag"].format(version)
    print(f"{name}: {step['repo']} {step['branch']}@{commit[:10]}, version {version}, tag {tag}")
    found = problems(name, version, parents)
    if tag_commit(step, tag) is not None:
        found.append(f"the tag {tag} exists already; a tag is not moved. Use `watch {name}` for its run")
    not_before = COMPOSE_DAY if "compose" in step else NOT_BEFORE
    if not_before is None:
        found.append("the owner has not named the day for the Compose forks (COMPOSE_DAY)")
    elif now() < not_before:
        found.append(f"it is before {not_before:%Y-%m-%d %H:%M} UTC, when the monthly limit is expected to reset")
    for problem in found:
        print(f"  BLOCKED: {problem}")
    make_tag = ["api", f"repos/{step['repo']}/git/refs", "-f", f"ref=refs/tags/{tag}", "-f", f"sha={commit}"]
    dispatch = ["workflow", "run", step["workflow"], "-R", step["repo"], "--ref", step["branch"],
                "-f", f"tag={tag}", "-f", "publishing_type=AUTOMATIC"]
    if not execute:
        print("  would run: gh " + " ".join(make_tag))
        if step.get("cancel_pushed"):
            print("  would cancel the run the tag starts (it is USER_MANAGED)")
        if step.get("dispatch"):
            print("  would run: gh " + " ".join(dispatch))
        print(f"  then: watch {name}, verify {name}")
        return 1 if found else 0
    if found:
        raise Stop("nothing was done")
    since = f"{now():%Y-%m-%dT%H:%M:%SZ}"
    gh(*make_tag)
    print(f"made {tag}")
    if step.get("cancel_pushed"):
        gh("run", "cancel", str(wait_for_run(step, tag, "push", since)), "-R", step["repo"])
        since = f"{now():%Y-%m-%dT%H:%M:%SZ}"
    if step.get("dispatch"):
        gh(*dispatch)
    watch(step, wait_for_run(step, tag, "workflow_dispatch" if step.get("dispatch") else "push", since), True)
    return verify(name, 60)


def watch_step(name, execute):
    step = STEPS[name]
    _, version, _ = head(step)
    tag = step["tag"].format(version)
    if tag_commit(step, tag) is None:
        raise Stop(f"there is no tag {tag} in {step['repo']}")
    runs = runs_of(step, tag, "workflow_dispatch" if step.get("dispatch") else "push")
    if not runs:
        raise Stop(f"no run of {step['workflow']} for {tag}")
    watch(step, runs[0]["id"], execute)
    return 0


def files_of(coordinate, version):
    """ (what is wrong, coordinates of the targets) for one coordinate, read from repo1. """
    wrong, targets = [], []
    for extension in ("pom", "module"):
        path = file_path(coordinate, version, extension)
        data = fetch(path)
        if data is None:
            if extension == "pom":
                return [f"{path} is not there"], []
            return wrong, targets  # a plugin marker and a plain zip have a POM only
        digest = fetch(path + ".sha1")
        if digest is None or digest.split()[0].decode() != hashlib.sha1(data).hexdigest():
            wrong.append(f"{path} does not match its .sha1")
    folder = path.rsplit("/", 1)[0]
    for variant in json.loads(data)["variants"]:
        at = variant.get("available-at")
        if at:
            targets.append((f"{at['group']}:{at['module']}", at["version"]))
        for file in variant.get("files", []):
            code, headers = curl(f"{folder}/{file['url']}", "--head")
            size = re.search(rb"(?im)^content-length: (\d+)", headers)
            if code == 404:
                wrong.append(f"{folder}/{file['url']} is not there")
            elif size is None or int(size[1]) != file["size"]:
                wrong.append(f"{folder}/{file['url']} has another size than its module says")
    return wrong, targets


def check(roots, version):
    """ (what is wrong, number of coordinates) for the roots and every target their modules name. """
    wrong, seen, todo = [], set(), [(root, version) for root in roots]
    with ThreadPoolExecutor(8) as pool:
        while todo:
            seen.update(todo)
            answers = list(pool.map(lambda item: files_of(*item), todo))
            wrong += [line for lines, _ in answers for line in lines]
            todo = sorted({target for _, targets in answers for target in targets} - seen)
    return wrong, len(seen)


def verify(name, minutes=0):
    step = STEPS[name]
    _, version, _ = head(step)
    deadline = time.monotonic() + minutes * 60
    while True:
        wrong, count = check(step["roots"], version)
        if not wrong:
            print(f"{name} {version}: {count} coordinates are on repo1.maven.org")
            return 0
        if time.monotonic() >= deadline:
            for line in wrong[:20]:
                print(f"  {line}")
            raise Stop(f"{name} {version}: {len(wrong)} problem(s) in {count} coordinates. Published files take up to "
                       "about 30 minutes to appear; run verify again before the next step.")
        time.sleep(POLL)


def status():
    for name, step in STEPS.items():
        commit, version, parents = head(step)
        tag = step["tag"].format(version)
        at = tag_commit(step, tag)
        print(f"{name:10}{version:22}{step['branch']}@{commit[:10]}  tag {tag}: {at[:10] if at else 'none'}  "
              f"Central: {len(on_central(step, version))} of {len(step['roots'])}")
    return 0


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("status", "run", "watch", "verify"))
    parser.add_argument("step", nargs="?", choices=tuple(STEPS))
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--compose", action="store_true", help="the step belongs to the Compose train")
    args = parser.parse_args(argv)
    if (args.command == "status") != (args.step is None):
        parser.error("status takes no step; run, watch and verify take one")
    if args.execute and args.step and args.compose != ("compose" in STEPS[args.step]):
        parser.error("core and plugin are the Compose train and need --compose; the other steps do not take it")
    try:
        if args.command == "status":
            return status()
        if args.command == "run":
            return run_step(args.step, args.execute)
        if args.command == "watch":
            return watch_step(args.step, args.execute)
        return verify(args.step)
    except Stop as stop:
        print(f"STOP: {stop}", file=sys.stderr)
        return stop.code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
