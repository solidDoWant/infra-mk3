#!/usr/bin/env python3
"""Tests lib/run-deadline.py: when ci-stages stops the stages, from the
TaskRun's and PipelineRun's limits in CI_RUN_LIMITS."""

import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "lib" / "run-deadline.py"
spec = importlib.util.spec_from_file_location("run_deadline", SCRIPT)
run_deadline = importlib.util.module_from_spec(spec)
spec.loader.exec_module(run_deadline)

# 2026-12-11T02:59:40Z
START = 1796957980


def limits(task_timeout="1h30m0s", pipeline_timeout="1h30m0s", task_start="2026-12-11T02:59:40Z",
           pipeline_start="2026-12-11T02:59:39Z"):
    return {"taskRun": {"start": task_start, "timeout": task_timeout},
            "pipelineRun": {"start": pipeline_start, "timeouts": {"pipeline": pipeline_timeout}}}


class RunDeadlineTest(unittest.TestCase):
    def test_go_durations(self):
        self.assertEqual(run_deadline.duration("1h30m0s"), 5400)
        self.assertEqual(run_deadline.duration("45m"), 2700)
        self.assertEqual(run_deadline.duration("1.5h"), 5400)
        self.assertEqual(run_deadline.duration("0s"), 0)
        self.assertIsNone(run_deadline.duration("1 hour"))
        self.assertIsNone(run_deadline.duration(""))

    def test_the_pipeline_limit_leaves_time_for_the_report(self):
        # insurgency-mapgen's master runs: both limits 1h30m, the PipelineRun
        # created a second before the TaskRun.
        self.assertEqual(run_deadline.stop_at(limits()), START - 1 + 5400 - run_deadline.REPORT_RESERVE)

    def test_a_shorter_task_limit_wins(self):
        self.assertEqual(run_deadline.stop_at(limits(task_timeout="1h")), START + 3600 - run_deadline.STEP_RESERVE)

    def test_no_pipeline_limit(self):
        self.assertEqual(run_deadline.stop_at(limits(pipeline_timeout="0s")), START + 5400 - run_deadline.STEP_RESERVE)

    def test_no_limits_means_no_stop(self):
        self.assertIsNone(run_deadline.stop_at(limits(task_timeout="0s", pipeline_timeout="0s")))
        self.assertIsNone(run_deadline.stop_at({}))
        self.assertIsNone(run_deadline.stop_at(None))
        self.assertIsNone(run_deadline.stop_at({"taskRun": "x", "pipelineRun": []}))
        self.assertIsNone(run_deadline.stop_at(limits(task_start="yesterday", pipeline_start=None)))

    def run_script(self, value, event="pull_request"):
        env = dict(os.environ, CI_RUN_LIMITS=value)
        return subprocess.run([sys.executable, "-I", str(SCRIPT), event], env=env, capture_output=True, text=True, timeout=30)

    def test_the_script_prints_the_stop_time(self):
        result = self.run_script(json.dumps(limits()))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), str(START - 1 + 5400 - run_deadline.REPORT_RESERVE))

    def test_a_push_run_stops_earlier_for_its_cleanup(self):
        # The cleanup ends when a pull request run would stop its stages: the
        # step and the report keep their time.
        result = self.run_script(json.dumps(limits()), "push")
        self.assertEqual(result.returncode, 0, result.stderr)
        end = START - 1 + 5400 - run_deadline.REPORT_RESERVE
        self.assertEqual(result.stdout.split(), [str(end - run_deadline.CLEANUP_RESERVE), str(end)])

    def test_the_script_prints_nothing_without_limits(self):
        for event in ("pull_request", "push"):
            for value in ("", "not json", "{}", "null"):
                result = self.run_script(value, event)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "", value)


if __name__ == "__main__":
    unittest.main()
