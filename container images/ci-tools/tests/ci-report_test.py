#!/usr/bin/env python3
"""Tests of ci-report against a local HTTP fake of the GitHub check-runs API."""
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), "bin", "ci-report")


class FakeGitHub(http.server.BaseHTTPRequestHandler):
    requests = []
    status = 201

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        FakeGitHub.requests.append((self.path, self.headers.get("Content-Type"), body))
        data = json.dumps({"message": "refused by the fake"} if FakeGitHub.status >= 400 else {"id": 1}).encode()
        self.send_response(FakeGitHub.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


POD_LOG = "\n".join([
    "==================== stage unit: passed in 5s ====================",
    "FAILED tests/not_this_one.py::test_passed_stage",
    "==================== stage sim-5: FAILED after 9s ====================",
    "::: memory during sim-5: total 1 MiB",
    "start of the log",
    "FAILED tests/sim/test_a.py::test_one[stock] - AssertionError: assert 1 == 2",
    "FAILED tests/sim/test_a.py::test_one[stock] - AssertionError: assert 1 == 2",
    "ERROR tests/sim/test_b.py::test_two",
    *["x" * 99] * 700,
    "=== 2 failed, 3 passed in 9.00s ===",
    "==================== stage sim-6: FAILED after 3s ====================",
    "--- FAIL: TestGo (0.00s)",
    "go output",
    "",
])


class FakeKube(http.server.BaseHTTPRequestHandler):
    requests = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        FakeKube.requests.append((self.path, self.headers.get("Authorization")))
        if "/log" in self.path:
            data = POD_LOG.encode()
        else:
            data = json.dumps({"items": [
                {"metadata": {"name": "run-ci-pod", "creationTimestamp": "2026-12-15T00:00:01Z"}},
                {"metadata": {"name": "run-ci-pod-retry1", "creationTimestamp": "2026-12-15T00:00:02Z"}},
            ]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


# A failed stage whose log holds a ';', which a form parser (githubgate's
# method-override guard) rejects; the passed stage has no log.
STAGES = [
    {"name": "lint", "result": "failed", "started": 1796207467, "ended": 1796207478, "seconds": 11,
     "report": 'error: "a"; expected "b"  [arg-type]\nlint failed: mypy'},
    {"name": "unit", "result": "passed", "started": 1796207467, "ended": 1796207517, "seconds": 50, "report": ""},
]


class CiReportTest(unittest.TestCase):
    def setUp(self):
        FakeGitHub.requests = []
        FakeGitHub.status = 201
        FakeKube.requests = []
        self.kube = http.server.HTTPServer(("127.0.0.1", 0), FakeKube)
        threading.Thread(target=self.kube.serve_forever, daemon=True).start()
        self.server = http.server.HTTPServer(("127.0.0.1", 0), FakeGitHub)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.kube.shutdown()  # twice is fine

    def run_report(self, stages=STAGES, kube=False):
        extra = {}
        if kube:
            directory = tempfile.mkdtemp()
            for name, content in (("token", "tok\n"), ("namespace", "ci-test\n")):
                with open(os.path.join(directory, name), "w") as f:
                    f.write(content)
            extra = {
                "CI_PIPELINERUN": "run",
                "CI_SERVICEACCOUNT_DIR": directory,
                "CI_KUBE_API_URL": f"http://127.0.0.1:{self.kube.server_port}",
            }
        env = dict(
            os.environ,
            STAGES=json.dumps(stages),
            CI_REPO="owner/repo",
            CI_REVISION="abc123",
            CI_GITHUB_API_URL=f"http://127.0.0.1:{self.server.server_port}",
            **extra,
        )
        return subprocess.run([sys.executable, SCRIPT], env=env, capture_output=True, text=True, timeout=60)

    def test_every_stage_gets_a_json_check_run(self):
        result = self.run_report()
        self.assertEqual(result.returncode, 1, result.stderr)  # a stage failed
        self.assertEqual(len(FakeGitHub.requests), 2)
        for path, content_type, body in FakeGitHub.requests:
            self.assertEqual(path, "/repos/owner/repo/check-runs")
            self.assertEqual(content_type, "application/json")
            json.loads(body)
        failed = json.loads(FakeGitHub.requests[0][2])
        self.assertEqual(failed["conclusion"], "failure")
        self.assertIn("; expected", failed["output"]["text"])

    def test_skipped_stages_are_reported_as_skipped_and_the_run_passes(self):
        note = "superseded: abc123def456"
        result = self.run_report([{"name": "lint", "result": "skipped", "note": note},
                                  {"name": "unit", "result": "passed"}])
        self.assertEqual(result.returncode, 0, result.stderr)
        skipped, passed = (json.loads(r[2]) for r in FakeGitHub.requests)
        self.assertEqual(skipped["conclusion"], "skipped")
        self.assertEqual(skipped["output"]["text"], note)
        self.assertNotIn("started_at", skipped)
        self.assertEqual(passed["conclusion"], "success")

    def test_stage_table_lines_are_printed_and_kept_in_the_check_runs(self):
        result = self.run_report([
            {"name": "unit", "result": "passed", "seconds": 59, "table": "58 40 512"},
            {"name": "sim", "result": "failed", "seconds": 600, "table": "sim-setup 12 - 900",
             "report": "ci-stages: stage sim stopped after its limit"},
            {"name": "docs", "result": "passed", "seconds": 3},
        ])
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("::: stage-table: unit wall 58 s, cpu 40 s, peak 512 MiB\n", result.stdout)
        self.assertIn("::: stage-table: sim-setup wall 12 s, cpu - s, peak 900 MiB\n", result.stdout)
        unit, sim, docs = (json.loads(r[2]) for r in FakeGitHub.requests)
        self.assertIn("::: stage-table: unit wall 58 s, cpu 40 s, peak 512 MiB", unit["output"]["summary"])
        self.assertIn("::: stage-table: sim-setup wall 12 s", sim["output"]["summary"])
        self.assertEqual(docs["output"]["summary"], "docs passed in 3s")

    def test_failed_stages_carry_their_failing_tests_and_the_end_of_their_log(self):
        stages = [{"name": "unit", "result": "passed"},
                  {"name": "sim-5", "result": "failed", "seconds": 9, "report": "FAILED test"},
                  {"name": "sim-6", "result": "failed", "seconds": 3, "report": ""}]
        result = self.run_report(stages, kube=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        selector, log = (r[0] for r in FakeKube.requests)
        self.assertIn("tekton.dev/pipelineRun%3Drun%2Ctekton.dev/pipelineTask%3Dci", selector)
        self.assertTrue(log.startswith("/api/v1/namespaces/ci-test/pods/run-ci-pod-retry1/log"), log)
        self.assertEqual(FakeKube.requests[0][1], "Bearer tok")
        _, sim5, sim6 = (json.loads(r[2])["output"]["text"] for r in FakeGitHub.requests)
        self.assertLessEqual(len(sim5), 65535)
        # Names first, once each; the cut log keeps its end; no other stage's lines.
        self.assertTrue(sim5.startswith("FAILED tests/sim/test_a.py::test_one[stock] - AssertionError: assert 1 == 2\nERROR tests/sim/test_b.py::test_two\n---\n"), sim5[:200])
        self.assertTrue(sim5.endswith("=== 2 failed, 3 passed in 9.00s ==="))
        self.assertIn("[... start of the log cut ...]", sim5)
        self.assertNotIn("memory during", sim5)
        self.assertNotIn("not_this_one", sim5)
        self.assertEqual(sim6, "--- FAIL: TestGo (0.00s)\n---\n--- FAIL: TestGo (0.00s)\ngo output")

    def test_an_unreadable_log_keeps_the_results_short_report(self):
        self.kube.shutdown()
        self.kube.server_close()
        result = self.run_report(kube=True)
        self.assertIn("logs could not be read", result.stderr)
        self.assertIn("; expected", json.loads(FakeGitHub.requests[0][2])["output"]["text"])

    def test_a_refused_check_run_logs_the_response_body(self):
        FakeGitHub.status = 400
        result = self.run_report()
        self.assertIn("check run for lint not created", result.stderr)
        self.assertIn("refused by the fake", result.stderr)


if __name__ == "__main__":
    unittest.main()
