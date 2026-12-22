#!/usr/bin/env python3
"""Tests lib/stages-report.py's stage summary: results, failure
reports and the size limit of the Task result."""

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import pathlib
import tempfile
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "lib" / "stages-report.py"
spec = importlib.util.spec_from_file_location("stages_report", SCRIPT)
stages_report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stages_report)
loader = importlib.machinery.SourceFileLoader("ci_report", str(SCRIPT.parent.parent / "bin" / "ci-report"))
ci_report = importlib.util.module_from_spec(importlib.util.spec_from_loader("ci_report", loader))
loader.exec_module(ci_report)


# The termination message the step's share of the pod's budget keeps: the
# pod has the step, the dind sidecar and Tekton's init containers. Measured:
# a githubgate run's message was cut at 2048 bytes.
TERMINATION_BUDGET = 2048


class StagesReportTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.out = pathlib.Path(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def stage(self, name, exit_code, log="", start=100, end=160, stats=None):
        if exit_code is not None:
            (self.out / f"{name}.exit").write_text(f"{exit_code}\n")
        (self.out / f"{name}.start").write_text(f"{start}\n")
        (self.out / f"{name}.end").write_text(f"{end}\n")
        (self.out / f"{name}.log").write_text(log)
        if stats:
            (self.out / f"{name}.stats").write_text(stats)

    @staticmethod
    def termination_message(raw):
        """The step's termination message as Tekton writes it, with the
        result and the step's start time."""
        return json.dumps(
            [{"key": "output", "value": raw, "type": 1},
             {"key": "StartedAt", "value": "2026-11-18T07:57:20.123Z", "type": 3}],
            separators=(",", ":"),
        ).encode()

    def run_report(self, *names):
        summary = self.out / "stages.json"
        self.assertEqual(stages_report.main(["stages-report.py", str(self.out), str(summary), *names]), 0)
        raw = summary.read_text()
        return raw, json.loads(raw)

    def test_a_failed_pytest_line_survives_when_many_stages_fail(self):
        timeout_log = "\n".join(f"tests/sim/test_{i}.py ........" for i in range(400)) + "\nsim stage stopped after its limit of 300 s"
        for name in ("unit", "sim", "sim-2", "sim-slow", "solve"):
            self.stage(name, 124, timeout_log)
        failing = "\n".join(f"tests/sim/test_other_{i}.py ......" for i in range(400))
        failing += "\nFAILED tests/sim/test_calibrate_report.py::test_the_report_lists_each_term_share - KeyError: 'share'"
        failing += "\n=========== 1 failed, 812 passed in 287.41s (0:04:47) ==========="
        self.stage("sim-slow-2", 1, failing)
        raw, summaries = self.run_report("unit", "sim", "sim-2", "sim-slow", "solve", "sim-slow-2")
        self.assertLessEqual(len(self.termination_message(raw)), TERMINATION_BUDGET)
        report = {s["name"]: s.get("report", "") for s in summaries}["sim-slow-2"]
        self.assertIn("FAILED tests/sim/test_calibrate_report.py::test_the_report_lists_each_term_share", report)

    def test_failed_lines_survive_among_eleven_stages(self):
        # The shape of insurgency-mapgen's run r9p9l: 11 stages, two stopped at the
        # limit with no failure named, two that name a failure and were also stopped.
        names = ["lint", "unit", "sim", "sim-2", "sim-slow", "sim-slow-2", "solve", "scripts", "trace-package", "docs", "chart"]
        noise = "\n".join(f"tests/sim/test_{i}.py ........" for i in range(300))
        for name in names:
            if name in ("sim", "sim-2"):
                self.stage(name, 124, noise + f"\n{name} stage stopped after its limit of 300 s")
            elif name in ("sim-slow", "sim-slow-2"):
                log = noise + f"\nFAILED tests/sim/test_calibrate_fit.py::test_{name.replace('-', '_')}_batches_keep_their_shape - AssertionError"
                self.stage(name, 124, log + f"\n{name} stage stopped after its limit of 300 s")
            else:
                self.stage(name, 0)
        raw, summaries = self.run_report(*names)
        self.assertLessEqual(len(self.termination_message(raw)), TERMINATION_BUDGET)
        reports = {s["name"]: s.get("report", "") for s in summaries}
        self.assertIn("FAILED tests/sim/test_calibrate_fit.py::test_sim", reports["sim-slow"])
        self.assertIn("FAILED tests/sim/test_calibrate_fit.py::test_sim", reports["sim-slow-2"])

    def test_a_failure_name_survives_four_time_limit_stops(self):
        # insurgency-mapgen run push-ttq7g: 4 stages stopped at the limit, 1 failed a test.
        names = ["lint", "unit", "sim", "sim-2", "sim-slow", "sim-slow-2", "solve", "scripts", "trace-package", "docs", "chart"]
        noise = "\n".join(f"tests/sim/test_{i}.py ........" for i in range(300))
        name = "tests/sim/test_calibrate_fit.py::test_the_report_is_identical_for_any_report_chunk_size"
        for n in names:
            if n in ("unit", "sim", "sim-2", "sim-slow"):
                self.stage(n, 124, noise + f"\n{n} stage stopped after its limit of 300 s")
            elif n == "sim-slow-2":
                self.stage(n, 124, noise + f"\nFAILED {name} - AssertionError\n{n} stage stopped after its limit of 300 s")
            else:
                self.stage(n, 0)
        raw, summaries = self.run_report(*names)
        self.assertLessEqual(len(self.termination_message(raw)), TERMINATION_BUDGET)
        self.assertIn(f"FAILED {name}", {s["name"]: s.get("report", "") for s in summaries}["sim-slow-2"])

    def test_one_failed_stage_keeps_its_markers_and_tail(self):
        log = "line\n" * 5 + "FAILED tests/a.py::test_b - AssertionError\n=== 1 failed, 3 passed in 1.2s ==="
        self.stage("unit", 1, log)
        _, summaries = self.run_report("unit")
        self.assertIn("FAILED tests/a.py::test_b", summaries[0]["report"])
        self.assertIn("1 failed, 3 passed", summaries[0]["report"])

    def test_a_stage_that_exited_zero_passed_and_its_time_is_in_the_table_only(self):
        self.stage("lint", 0, stats="memory_peak 2147483648\nusage_usec 30000000\n")
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            _, summaries = self.run_report("lint")
        self.assertEqual(summaries, [{"name": "lint", "result": "passed", "seconds": 60}])
        self.assertIn("lint         passed    60s", printed.getvalue())

    def test_the_table_shows_memory_and_cpu_use(self):
        self.stage("lint", 0, stats="memory_peak 2147483648\nusage_usec 30000000\n")
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            self.run_report("lint")
        self.assertIn("2.0 GiB", printed.getvalue())
        self.assertIn("0.5", printed.getvalue())

    def test_many_passed_stages_and_a_long_failure_fit_the_termination_message(self):
        names = [f"stage-{n}" for n in range(12)]
        for name in names:
            self.stage(name, 0, stats="memory_peak 3058642944\nusage_usec 224500000\n")
        self.stage("e2e", 1, log="--- FAIL: TestTokenModeOnKind\n" + "z" * 20000)
        raw, summaries = self.run_report(*names, "e2e")
        self.assertLessEqual(len(self.termination_message(raw)), TERMINATION_BUDGET)
        self.assertIn("--- FAIL: TestTokenModeOnKind", summaries[-1]["report"])

    def test_fifteen_passed_stages_leave_room_for_a_failed_stages_named_failures(self):
        # insurgency-mapgen's master run: 14 passed stages with long names and
        # times, and one failed pytest stage whose report came out empty.
        names = ["lint", "unit", "sim-2", "sim-3", "sim-4", "sim-pipeline", "sim-slow", "sim-slow-2",
                 "solve", "scripts", "trace-package", "docs", "chart", "cleanup"]
        for name in names:
            self.stage(name, 0, stats="memory_peak 3058642944\nusage_usec 224500000\n")
        failed = "".join(f"FAILED tests/sim/test_resim.py::test_case_number_{n}_re_simulates - assert\n" for n in range(8))
        self.stage("sim", 1, log="....\n=== short test summary info ===\n" + failed + "=== 8 failed, 970 passed in 1071.35s ===\n")
        raw, summaries = self.run_report(*names, "sim")
        self.assertLessEqual(len(self.termination_message(raw)), TERMINATION_BUDGET)
        self.assertIn("FAILED tests/sim/test_resim.py::test_case_number_0_re_simulates", summaries[-1]["report"])
        self.assertEqual(json.loads(raw)[0], {"name": "lint", "result": "passed", "seconds": 60})

    def test_a_stage_keeps_its_last_stage_table_line(self):
        self.stage("unit", 0)
        (self.out / "unit.table").write_text(
            "::: stage-table: unit wall 10 s, cpu 5 s, peak 100 MiB\n"
            "not a table line\n"
            "::: stage-table: unit wall 58 s, cpu 40 s, peak 512 MiB\n")
        self.stage("sim", 0)
        (self.out / "sim.table").write_text("::: stage-table: sim-setup wall 12 s, cpu - s, peak 900 MiB\n")
        self.stage("docs", 0)
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            _, summaries = self.run_report("unit", "sim", "docs")
        self.assertEqual(summaries, [
            {"name": "unit", "result": "passed", "table": "58 40 512"},
            {"name": "sim", "result": "passed", "table": "sim-setup 12 - 900"},
            {"name": "docs", "result": "passed", "seconds": 60},
        ])
        self.assertIn("::: stage-table: unit wall 58 s, cpu 40 s, peak 512 MiB\n", printed.getvalue())
        self.assertIn("::: stage-table: sim-setup wall 12 s, cpu - s, peak 900 MiB\n", printed.getvalue())

    def test_a_malformed_stage_table_line_is_left_out(self):
        self.stage("unit", 0)
        (self.out / "unit.table").write_text('::: stage-table: unit wall 5"; s, cpu 1 s, peak 2 MiB\n')
        _, summaries = self.run_report("unit")
        self.assertNotIn("table", summaries[0])

    def test_finished_stages_keep_their_lines_in_a_run_stopped_at_its_time_limit(self):
        # insurgency-mapgen's master stages: the ones that finished passed and
        # wrote their line; ci-stages stopped the rest before the time limit.
        names = ["lint", "unit", "sim", "sim-2", "sim-3", "sim-4", "sim-pipeline", "sim-slow", "sim-slow-2",
                 "solve", "scripts", "trace-package", "docs", "scoreboard", "chart"]
        stopped = ("sim-slow", "sim-slow-2", "solve")
        noise = "\n".join(f"tests/sim/test_{i}.py ........" for i in range(300))
        for n, name in enumerate(names):
            if name in stopped:
                self.stage(name, 143, noise + "\nci-stages: stopped after its limit: the run's time limit",
                           end=5160)
            else:
                self.stage(name, 0, end=100 + 1000 + n)
                (self.out / f"{name}.table").write_text(
                    f"::: stage-table: {name} wall {1000 + n} s, cpu {3000 + n} s, peak {12000 + n} MiB\n")
        raw, summaries = self.run_report(*names)
        self.assertLessEqual(len(self.termination_message(raw)), TERMINATION_BUDGET)
        by_name = {s["name"]: s for s in summaries}
        for n, name in enumerate(names):
            if name in stopped:
                self.assertEqual(by_name[name]["result"], "failed")
                self.assertIn("stopped after its limit", by_name[name]["report"])
            else:
                self.assertEqual(by_name[name]["table"], f"{1000 + n} {3000 + n} {12000 + n}")

    def fits(self, raw):
        self.assertLessEqual(stages_report.wrapped_length(raw), stages_report.RESULT_LIMIT)
        self.assertLessEqual(len(self.termination_message(raw)), TERMINATION_BUDGET)
        self.assertLessEqual(len(raw) + sum(raw.count(c) for c in '"\\'), 1800)  # tekton-step.sh's own limit

    def test_stage_table_entries_give_way_to_a_failure_report(self):
        names = [f"stage-with-a-long-name-{n}" for n in range(35)]
        for name in names:
            self.stage(name, 0)
            (self.out / f"{name}.table").write_text(f"::: stage-table: {name} wall 1234 s, cpu 12345 s, peak 12345 MiB\n")
        failed = "".join(f"FAILED tests/sim/test_resim.py::test_case_number_{n}_re_simulates - assert\n" for n in range(8))
        self.stage("sim", 1, log="=== short test summary info ===\n" + failed + "=== 8 failed, 970 passed in 1071.35s ===\n")
        raw, summaries = self.run_report(*names, "sim")
        self.fits(raw)
        self.assertIn("FAILED tests/sim/test_resim.py::test_case_number_0_re_simulates", summaries[-1]["report"])
        stages = {s["name"]: s for s in ci_report.ungroup(summaries)}
        # The first stages keep theirs; the last ones' are left out.
        self.assertEqual(stages[names[0]]["table"], "1234 12345 12345")
        self.assertEqual(stages[names[-1]], {"name": names[-1], "result": "passed", "seconds": 60})

    def write_run(self, stages, note="nothing to test"):
        """Writes a run's stages, each "name result seconds[ wall cpu peak queued]"."""
        for n, line in enumerate(stages):
            name, result, seconds, *table = line.split()
            log = {"passed": "", "skipped": note, "failed": "x\n" * 40 + f"FAILED tests/sim/test_{n}.py::test_the_{n}_rule_holds_for_every_map - assert 1 == 2\n"}[result]
            self.stage(name, {"passed": 0, "skipped": "skipped", "failed": 1}[result], log, start=1797900000, end=1797900000 + int(seconds))
            if table:
                (self.out / f"{name}.table").write_text("::: stage-table: {} wall {} s, cpu {} s, peak {} MiB, queued {} s\n".format(name, *table))
        return [line.split()[0] for line in stages]

    def test_finished_master_runs_fit_and_keep_every_stage(self):
        # insurgency-mapgen's master runs of 2026-12-21: 28 stages, 3 to 10
        # failed. None fit, so none had a report task.
        for run, stages in json.loads((SCRIPT.parent.parent / "tests" / "master-runs.json").read_text()).items():
            with self.subTest(run):
                stages = stages.split(";")
                raw, summaries = self.run_report(*self.write_run(stages))
                self.fits(raw)
                got = {s["name"]: s for s in ci_report.ungroup(summaries)}
                self.assertEqual({n: s["result"] for n, s in got.items()}, {s.split()[0]: s.split()[1] for s in stages})
                self.assertGreaterEqual(sum("FAILED tests/sim/test_" in s.get("report", "") for s in got.values()), 1)
                for line in stages:
                    name, result, seconds, *table = line.split()
                    if table:
                        self.assertEqual(got[name]["table"], " ".join(table))
                    elif result == "passed":
                        self.assertEqual(got[name]["seconds"], int(seconds))
                # tekton-step.sh and promote.sh look for this entry (cleanup failed in 3 of the runs).
                self.assertEqual('{"name":"cleanup","result":"passed"' in raw, stages[-1].startswith("cleanup passed"))
                self.tearDown()
                self.setUp()

    def test_detail_goes_before_a_name_or_a_result(self):
        # Every size of run, in every mix of results, with the longest names
        # ci-config allows (31 characters) and full tables.
        for count in (1, 5, 15, 28, 40, 45, 60, 200):
            for kinds in (("failed",), ("passed",), ("skipped",), ("passed", "failed"), ("passed", "failed", "skipped")):
                with self.subTest(count=count, kinds=kinds):
                    stages = [f"{f'stage-{n:03}-':x<31} {kinds[n % len(kinds)]} 10799" for n in range(count)]
                    stages = [s if "skipped" in s else s + " 10799 123456 123456 10799" for s in stages]
                    names = self.write_run([*stages, "cleanup passed 12"], note="n" * 120)
                    for n, name in enumerate(names):  # notes that can't share an entry
                        if "skipped" in stages[min(n, count - 1)] and name != "cleanup":
                            (self.out / f"{name}.log").write_text(f"{n} " + "n" * 116)
                    raw, summaries = self.run_report(*names)
                    self.fits(raw)
                    self.assertIn('{"name":"cleanup","result":"passed"', raw)
                    if count <= 40:
                        self.assertEqual({s["name"]: s["result"] for s in ci_report.ungroup(summaries)},
                                         {s.split()[0]: s.split()[1] for s in [*stages, "cleanup passed 12"]})
                    if count >= 60:
                        counts = {k: sum(f" {k} " in s for s in stages) + (k == "passed") for k in ("passed", "failed", "skipped")}
                        self.assertEqual(summaries[-1], {"name": "stages", "result": "overflow", **{k: v for k, v in counts.items() if v}})
                    self.tearDown()
                    self.setUp()

    def test_a_stage_table_line_with_the_queued_time_is_kept(self):
        self.stage("unit", 0)
        (self.out / "unit.table").write_text("::: stage-table: unit wall 98 s, cpu 432 s, peak 1597 MiB, queued 12 s\n")
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            _, summaries = self.run_report("unit")
        self.assertEqual(summaries, [{"name": "unit", "result": "passed", "table": "98 432 1597 12"}])
        self.assertIn("::: stage-table: unit wall 98 s, cpu 432 s, peak 1597 MiB, queued 12 s\n", printed.getvalue())

    def test_a_stage_that_exited_non_zero_failed_with_its_failure_lines_and_tail(self):
        log = "ok  a\n--- FAIL: TestPush (0.1s)\n    Error Trace: push_test.go:12\n" + "".join(f"line {n}\n" for n in range(40))
        self.stage("unit", 2, log=log)
        _, summaries = self.run_report("unit")
        report = summaries[0]["report"]
        self.assertEqual(summaries[0]["result"], "failed")
        self.assertIn("--- FAIL: TestPush (0.1s)", report)
        self.assertIn("Error Trace: push_test.go:12", report)
        self.assertIn("line 39", report)
        self.assertNotIn("line 19\n", report)

    def test_a_skipped_stage_carries_its_note_and_no_report(self):
        self.stage("sim", "skipped", log="superseded: abc123def456\n")
        _, summaries = self.run_report("sim")
        self.assertEqual(summaries, [{"name": "sim", "result": "skipped", "note": "superseded: abc123def456"}])

    def run_of(self, skipped, passed, note):
        """The result of a run of insurgency-mapgen's 26 stages, and its message."""
        for name in skipped:
            self.stage(name, "skipped", note.replace("NAME", name))
        for name in passed:
            self.stage(name, 0)
            (self.out / f"{name}.table").write_text(f"::: stage-table: {name} wall 1185 s, cpu 1281 s, peak 1642 MiB\n")
        return self.run_report(*skipped, *passed)

    SIM = [f"sim-{i}" for i in range(2, 16)] + ["sim", "sim-pipeline", "sim-slow", "sim-slow-2", "sim-slow-3", "solve", "perf", "scripts"]

    def test_a_small_pull_requests_many_skipped_stages_fit_the_termination_message(self):
        # Each note names its stage. With an entry per stage this was cut at 2048 bytes.
        raw, _ = self.run_of(self.SIM, ["lint", "unit", "docs", "test-guard"],
                             "fast-lane: NAME skipped: no test of it reaches the changed files")
        self.assertLessEqual(stages_report.wrapped_length(raw), stages_report.RESULT_LIMIT)
        self.assertLessEqual(len(self.termination_message(raw)), TERMINATION_BUDGET)
        self.assertEqual(raw.count('"table"'), 4)

    def test_a_superseded_push_fits_and_every_stage_is_named(self):
        names = [*self.SIM, "lint", "unit", "docs", "test-guard"]
        raw, summaries = self.run_of(names, [], "superseded: superseded by abc123def456")
        self.assertLessEqual(len(self.termination_message(raw)), TERMINATION_BUDGET)
        self.assertEqual(summaries, [{"names": names, "result": "skipped", "note": "superseded: superseded by abc123def456"}])

    def test_an_empty_shared_cache_is_in_the_result_and_still_fits(self):
        self.stage("unit", 1, "\n".join(f"FAILED tests/test_{i}.py::test_x" for i in range(200)))
        (self.out / "cache-empty").touch()
        raw, summaries = self.run_report("unit")
        self.assertEqual(summaries[-1], {"name": "ci-cache", "result": "empty"})
        self.assertEqual(summaries[0]["result"], "failed")
        self.assertLessEqual(stages_report.wrapped_length(raw), stages_report.RESULT_LIMIT)

    def test_a_stage_without_an_exit_status_failed(self):
        self.stage("e2e", None)
        _, summaries = self.run_report("e2e")
        self.assertEqual(summaries[0]["result"], "failed")

    def test_the_summary_fits_the_task_result_limit_with_long_failure_logs(self):
        long_line = "x\"\\é" * 400
        for name in ("lint", "unit", "e2e"):
            self.stage(name, 1, log="\n".join(f"--- FAIL: Test{n} {long_line}" for n in range(30)))
        self.stage("docs", 0)
        raw, summaries = self.run_report("lint", "unit", "e2e", "docs")
        self.assertLessEqual(len(self.termination_message(raw)), TERMINATION_BUDGET)
        for summary in summaries[:3]:
            self.assertTrue(summary["report"].startswith("--- FAIL: Test0"))
            self.assertIn("[...]", summary["report"])

    def test_a_go_test_failure_report_fits_the_termination_message(self):
        log = "".join(f"ok  \tgithub.com/x/pkg{n}\t1.0s\n" for n in range(60))
        log += "--- FAIL: TestA (0.00s)\n    a_test.go:6: \"quoted\" failure\nFAIL\tgithub.com/x/pkg\t1.0s\n" * 20
        for name in ("unit", "generate"):
            self.stage(name, 2, log=log)
        self.stage("lint", 0)
        raw, summaries = self.run_report("lint", "unit", "generate")
        self.assertLessEqual(len(self.termination_message(raw)), TERMINATION_BUDGET)
        self.assertIn("--- FAIL: TestA", summaries[1]["report"])

    def test_the_failure_reports_use_the_space_left(self):
        self.stage("unit", 1, log="--- FAIL: TestA\n" + "y" * 10000)
        raw, _ = self.run_report("unit")
        self.assertGreater(len(self.termination_message(raw)), TERMINATION_BUDGET - 768)


if __name__ == "__main__":
    unittest.main()
