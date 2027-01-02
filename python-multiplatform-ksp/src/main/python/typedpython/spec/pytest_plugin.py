"""pytest plugin: one `@spec` is one test item (SPEC N-18, #736). Use `-p typedpython.spec.pytest_plugin`.

Items come from `test_*.py` files and from `spec_*.py` / `*_spec.py` files. A violation is a failure with the shrunk
values and the replay command; a spec with no body is counted and listed apart from passes and skips.
"""
import fnmatch

import pytest

from typedpython.spec.cli import replay_command
from typedpython.spec.collect import PATTERNS
from typedpython.spec.core import Spec
from typedpython.spec.run import run_spec


def pytest_addoption(parser):
    group = parser.getgroup("typedpython-spec")
    group.addoption("--spec-seed", type=int, default=None, help="seed for @spec values (default: new, always shown)")
    group.addoption("--spec-count", type=int, default=200, help="values tried for each @spec")
    group.addoption("--spec-timeout", type=float, default=10.0, help="seconds one value may run")


class SpecFailure(Exception):
    pass


class SpecItem(pytest.Item):
    def __init__(self, *, spec: Spec, **kwargs):
        super().__init__(**kwargs)
        self.spec = spec

    def runtest(self):
        if self.spec.unwritten:
            self.user_properties.append(("typedpython_spec", "unwritten"))
            return
        cfg = self.config
        r = run_spec(self.spec, seed=cfg.getoption("--spec-seed"), count=cfg.getoption("--spec-count"),
                     timeout=cfg.getoption("--spec-timeout"))
        if r.status == "tested":
            return
        lines = [f"{self.spec.id}: {self.spec.sentence}", ""]
        lines += [f"  {name} = {text}" for name, text in r.arguments.items()]
        if r.status == "violated":
            lines += [f"  error: {r.error}", f"  seed: {r.seed}", f"  replay: {replay_command(self.spec, r)}"]
            if "shrunk in" not in r.detail:
                lines.append(f"  note: {r.detail}")
        else:
            label = {"no-value": "no value meets the assumptions", "timeout": "timeout", "error": "error"}[r.status]
            lines += [f"  {label}: {r.detail}", f"  seed: {r.seed}"]
            if r.status == "timeout":
                lines.append(f"  replay: {replay_command(self.spec, r)}")
        raise SpecFailure("\n".join(lines))

    def repr_failure(self, excinfo, style=None):
        if isinstance(excinfo.value, SpecFailure):
            return str(excinfo.value)
        return super().repr_failure(excinfo, style)

    def reportinfo(self):
        return self.path, self.spec.line - 1, f"spec {self.spec.id}"


@pytest.hookimpl(tryfirst=True)
def pytest_pycollect_makeitem(collector, name, obj):
    s = getattr(obj, "__typedpython_spec__", None)
    if isinstance(s, Spec) and s.function is obj and name == obj.__name__ and obj.__module__ == collector.obj.__name__:
        return SpecItem.from_parent(collector, name=s.id, spec=s)
    return None


def pytest_collect_file(file_path, parent):
    name = file_path.name
    if parent.session.isinitpath(file_path):
        return None  # pytest collects a file named on the command line itself
    if any(fnmatch.fnmatch(name, p) for p in PATTERNS) and not any(
            fnmatch.fnmatch(name, p) for p in parent.config.getini("python_files")):
        return pytest.Module.from_parent(parent, path=file_path)
    return None


def pytest_report_teststatus(report, config):
    if report.when == "call" and ("typedpython_spec", "unwritten") in report.user_properties:
        return "unwritten", "u", "UNWRITTEN"
    return None


def pytest_terminal_summary(terminalreporter):
    reports = terminalreporter.stats.get("unwritten", [])
    if reports:
        terminalreporter.section("unwritten specs")
        for r in reports:
            terminalreporter.write_line(r.nodeid)
