#!/usr/bin/env python3
"""Tests of central_train.py. GitHub and Maven Central are replaced: nothing here reaches the network."""
import contextlib
import datetime
import io
import unittest
from unittest import mock

import central_train as train

AFTER = train.NOT_BEFORE + datetime.timedelta(hours=1)
NOTE = [{"message": "The job was not acquired by Runner of type hosted even after multiple attempts"}]


def job(name, conclusion, ran=True, number=1):
    return dict(id=number, name=name, conclusion=conclusion, runner_name="r1" if ran else "", steps=[1] if ran else [])


class Watch(unittest.TestCase):
    """ `watch` over a run whose attempts are given as lists of jobs. """

    def follow(self, *attempts, execute=True, notes=NOTE):
        left, self.calls = list(attempts), []

        def api(path, ok=False):
            if path.endswith("/annotations"):
                return notes
            if "/jobs" in path:
                return dict(jobs=left[0])
            good = all(j["conclusion"] in ("success", "skipped") for j in left[0])
            return dict(status="completed", conclusion="success" if good else "failure")

        def gh(*args, ok=False):
            self.calls.append(args)
            left.pop(0)

        with mock.patch.object(train, "api", api), mock.patch.object(train, "gh", gh), \
                mock.patch.object(train.time, "sleep"), contextlib.redirect_stdout(io.StringIO()):
            train.watch(train.STEPS["pmp"], 7, execute)

    def test_a_job_no_runner_took_is_started_again(self):
        self.follow([job("bundle", "cancelled", ran=False), job("upload", "skipped", ran=False)],
                    [job("bundle", "success"), job("upload", "success")])
        self.assertEqual([("run", "rerun", "7", "-R", "thisisthepy/python-multiplatform", "--failed")], self.calls)

    def test_nothing_is_started_again_without_execute(self):
        with self.assertRaisesRegex(train.Stop, "no runner picked up"):
            self.follow([job("bundle", "cancelled", ran=False)], execute=False)
        self.assertEqual([], self.calls)

    def test_the_restarts_end(self):
        with self.assertRaisesRegex(train.Stop, "8 restarts"):
            self.follow(*[[job("bundle", "cancelled", ran=False)]] * 10)
        self.assertEqual(train.MAX_RESTARTS, len(self.calls))

    def test_a_failed_upload_is_never_started_again(self):
        with self.assertRaisesRegex(train.Stop, "THE UPLOAD FAILED") as stop:
            self.follow([job("bundle", "success"), job("Upload to the Central Portal", "failure")])
        self.assertEqual((3, []), (stop.exception.code, self.calls))

    def test_a_job_that_ran_and_failed_is_not_started_again_with_an_idle_one(self):
        with self.assertRaisesRegex(train.Stop, "failed before the upload"):
            self.follow([job("bundle", "failure"), job("other", "cancelled", ran=False)])
        self.assertEqual([], self.calls)

    def test_a_job_somebody_cancelled_is_not_started_again(self):
        with self.assertRaisesRegex(train.Stop, "failed before the upload"):
            self.follow([job("bundle", "cancelled", ran=False)], notes=[])
        self.assertEqual([], self.calls)


class Run(unittest.TestCase):
    """ `run` with a branch at 1.0.1 and nothing on Maven Central. """

    def start(self, name, execute=True, moment=AFTER, parents=2, tag=None, central=()):
        self.calls, self.out = [], io.StringIO()
        with mock.patch.object(train, "now", lambda: moment), \
                mock.patch.object(train, "head", lambda step: ("c" * 40, "1.0.1", parents)), \
                mock.patch.object(train, "tag_commit", lambda step, name: tag), \
                mock.patch.object(train, "on_central", lambda step, version: [r for r in step["roots"] if r in central]), \
                mock.patch.object(train, "gh", lambda *args, ok=False: self.calls.append(args)), \
                mock.patch.object(train, "wait_for_run", lambda step, tag, event, since: event), \
                mock.patch.object(train, "watch", lambda step, run, execute: self.calls.append(("watch", run))), \
                mock.patch.object(train, "verify", lambda name, minutes: 0), contextlib.redirect_stdout(self.out):
            return train.run_step(name, execute)

    def test_the_tag_goes_on_the_head_and_its_run_is_followed(self):
        self.assertEqual(0, self.start("packpack"))
        self.assertIn("ref=refs/tags/packpack-v1.0.1", self.calls[0])
        self.assertIn("sha=" + "c" * 40, self.calls[0])
        self.assertEqual([("watch", "push")], self.calls[1:])

    def test_the_run_a_core_tag_starts_is_cancelled_and_an_automatic_one_started(self):
        with mock.patch.object(train, "COMPOSE_DAY", train.NOT_BEFORE):
            self.start("core")
        self.assertEqual(("run", "cancel", "push"), self.calls[1][:3])
        self.assertIn("publishing_type=AUTOMATIC", self.calls[2])
        self.assertEqual(("watch", "workflow_dispatch"), self.calls[3])

    def test_without_execute_nothing_happens(self):
        for name in train.STEPS:
            self.start(name, execute=False)
            self.assertEqual([], self.calls)

    def test_what_blocks_a_step(self):
        before = train.NOT_BEFORE - datetime.timedelta(seconds=1)
        for case, name, why in ((dict(moment=before), "packpack", "it is before"),
                                (dict(tag="d" * 40), "packpack", "a tag is not moved"),
                                (dict(central=train.STEPS["packpack"]["roots"]), "packpack", "on Maven Central already"),
                                (dict(), "toolchain", "packpack 1.0.1 is not on Maven Central"),
                                (dict(), "plugin", "core 1.0.1 is not on Maven Central"),
                                (dict(parents=1), "core", "not a merge commit")):
            with self.subTest(why), self.assertRaises(train.Stop):
                self.start(name, **case)
            self.assertIn(why, self.out.getvalue())
            self.assertEqual([], self.calls)


class Trains(unittest.TestCase):
    def test_compose_waits_for_the_owner(self):
        self.assertEqual(["core", "plugin"], [name for name, step in train.STEPS.items() if "compose" in step])
        self.assertIsNone(train.COMPOSE_DAY)
        with mock.patch.object(train, "now", lambda: train.NOT_BEFORE + datetime.timedelta(days=3650)), \
                mock.patch.object(train, "on_central", lambda step, version: []):
            with mock.patch.object(train, "head", lambda step: ("c" * 40, "1.0.1", 2)), \
                    mock.patch.object(train, "tag_commit", lambda step, tag: None), \
                    mock.patch.object(train, "gh", self.fail), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertRaises(train.Stop, train.run_step, "core", True)
        self.assertIn("the owner has not named the day", out.getvalue())

    def test_execute_names_the_train(self):
        for args in (["run", "core", "--execute"], ["watch", "plugin", "--execute"], ["run", "pmp", "--execute", "--compose"]):
            with self.subTest(args), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                train.main(args)


class Properties(unittest.TestCase):
    def test_the_version_of_a_library_only_release_has_the_suffix(self):
        version = train.STEPS["pmp"]["version"]
        self.assertEqual("3.15.0-1", version(train.read_properties("# x=2\npythonVersion=3.15.0\nlibraryVersionSuffix=1\n")))
        self.assertEqual("3.15.0", version(train.read_properties("pythonVersion=3.15.0\nlibraryVersionSuffix=\n")))


if __name__ == "__main__":
    unittest.main()
