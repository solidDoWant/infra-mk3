#!/usr/bin/env python3
"""Tests of ci-report against a local HTTP fake of the GitHub check-runs API."""
import http.server
import json
import os
import subprocess
import sys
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
        self.server = http.server.HTTPServer(("127.0.0.1", 0), FakeGitHub)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()

    def run_report(self, stages=STAGES):
        env = dict(
            os.environ,
            STAGES=json.dumps(stages),
            CI_REPO="owner/repo",
            CI_REVISION="abc123",
            CI_GITHUB_API_URL=f"http://127.0.0.1:{self.server.server_port}",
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

    def test_a_refused_check_run_logs_the_response_body(self):
        FakeGitHub.status = 400
        result = self.run_report()
        self.assertIn("check run for lint not created", result.stderr)
        self.assertIn("refused by the fake", result.stderr)


if __name__ == "__main__":
    unittest.main()
