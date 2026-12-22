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
        status = FakeGitHub.status
        # Like GitHub: a details_url that is not an http(s) URL fails validation.
        url = json.loads(body).get("details_url")
        if url is not None and not url.startswith(("https://", "http://")):
            status = 422
        data = json.dumps({"message": "refused by the fake"} if status >= 400 else {"id": 1}).encode()
        self.send_response(status)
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

    def test_grouped_skipped_stages_each_get_their_check_run_and_note(self):
        result = self.run_report([
            {"names": ["sim", "sim-2"], "result": "skipped", "note": "fast-lane: {name} skipped: no test"},
            {"name": "unit", "result": "passed", "seconds": 5},
        ])
        self.assertEqual(result.returncode, 0, result.stderr)
        bodies = [json.loads(body) for _, _, body in FakeGitHub.requests]
        self.assertEqual(
            [(b["name"], b["conclusion"], b["output"]["text"]) for b in bodies],
            [("stage: sim", "skipped", "fast-lane: sim skipped: no test"),
             ("stage: sim-2", "skipped", "fast-lane: sim-2 skipped: no test"),
             ("stage: unit", "success", "")],
        )

    def test_packed_stages_each_get_their_check_run(self):
        result = self.run_report([
            {"result": "passed", "stages": "lint 31;sim 5887 1872 1476 5196;docs"},
            {"result": "failed", "stages": "unit 7"},
            {"result": "skipped", "stages": "perf"},
        ])
        self.assertEqual(result.returncode, 1, result.stderr)
        bodies = [json.loads(body) for _, _, body in FakeGitHub.requests]
        self.assertEqual([(b["output"]["title"], b["conclusion"]) for b in bodies],
                         [("lint passed in 31s", "success"), ("sim passed in 5887s", "success"), ("docs passed", "success"),
                          ("unit failed in 7s", "failure"), ("perf skipped", "skipped")])
        self.assertIn("::: stage-table: sim wall 5887 s, cpu 1872 s, peak 1476 MiB, queued 5196 s", bodies[1]["output"]["summary"])

    def test_a_result_without_room_for_the_names_is_reported_and_says_so(self):
        cleanup = {"name": "cleanup", "result": "passed"}
        for counts, code, conclusion in (({"passed": 58, "failed": 2}, 1, "failure"), ({"passed": 60}, 0, "neutral")):
            FakeGitHub.requests = []
            # Without the pod's log: what the counts alone can say.
            result = self.run_report([cleanup, {"name": "stages", "result": "overflow", **counts}])
            self.assertEqual(result.returncode, code, result.stderr)
            (body,) = [json.loads(r[2]) for r in FakeGitHub.requests]
            self.assertEqual((body["name"], body["conclusion"]), ("ci stages", conclusion))
            self.assertIn(f"too many stages for the stages result: {counts['passed']} passed, {counts.get('failed', 0)} failed", body["output"]["title"])
            self.assertIn("could not be read from the ci pod's log", result.stderr)

    def test_a_result_without_room_for_the_names_takes_the_stages_from_the_pods_log(self):
        global POD_LOG
        saved = POD_LOG
        POD_LOG = "\n".join([
            f"::: ci-stages {NONCE} start",
            f"::: ci-stages {NONCE} stage unit passed 100 107",
            f"::: ci-stages {NONCE} log sim",
            "FAILED tests/sim/test_a.py::test_one",
            f"::: ci-stages {NONCE} stage sim failed 100 109",
            "",
        ])
        try:
            result = self.run_report([{"name": "stages", "result": "overflow", "passed": 1, "failed": 1}], kube=True)
        finally:
            POD_LOG = saved
        self.assertEqual(result.returncode, 1, result.stderr)
        bodies = [json.loads(r[2]) for r in FakeGitHub.requests]
        self.assertEqual([(b["name"], b["conclusion"]) for b in bodies],
                         [("ci stages", "failure"), ("stage: unit", "success"), ("stage: sim", "failure")])
        self.assertIn("FAILED tests/sim/test_a.py::test_one", bodies[2]["output"]["text"])

    def test_an_empty_shared_cache_gets_a_neutral_check_run_and_the_run_passes(self):
        result = self.run_report([{"name": "unit", "result": "passed", "seconds": 5}, {"name": "ci-cache", "result": "empty"}])
        self.assertEqual(result.returncode, 0, result.stderr)
        bodies = [json.loads(body) for _, _, body in FakeGitHub.requests]
        self.assertEqual({b["name"]: b["conclusion"] for b in bodies}, {"ci cache": "neutral", "stage: unit": "success"})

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

    def test_a_marked_log_keeps_a_nested_ci_stages_headers(self):
        global POD_LOG
        saved = POD_LOG
        POD_LOG = "\n".join([
            f"::: ci-stages {NONCE} start",
            f"::: ci-stages {NONCE} log e2e",
            "==================== stage e2e: FAILED after 9s ====================",
            "outer start",
            f"::: ci-stages {OTHER} start",
            "==================== stage lint: passed in 1s ====================",
            "FAILED inner",
            f"::: ci-stages {OTHER} stage lint passed 1 2",
            "outer end",
            f"::: ci-stages {NONCE} stage e2e failed 1 10",
            "stage e2e: FAILED after 9s (its log is above, printed when it ended)",
            "",
        ])
        try:
            result = self.run_report([{"name": "e2e", "result": "failed", "seconds": 9, "report": ""}], kube=True)
        finally:
            POD_LOG = saved
        self.assertEqual(result.returncode, 1, result.stderr)
        text = json.loads(FakeGitHub.requests[0][2])["output"]["text"]
        self.assertTrue(text.startswith("FAILED inner\n---\nouter start\n"), text)
        self.assertTrue(text.endswith(f"::: ci-stages {OTHER} stage lint passed 1 2\nouter end"), text)
        self.assertNotIn("its log is above", text)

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


NONCE = "0123456789abcdef01234567"
OTHER = "ffffffffffffffffffffffff"
# A log in which one stage, unit, ends.
LIVE_ONE_STAGE = "\n".join([
    f"::: ci-stages {NONCE} start",
    f"::: ci-stages {NONCE} stage unit passed 1796207467 1796207517",
    "",
])


class FakeLiveKube(http.server.BaseHTTPRequestHandler):
    """The ci pod for the live report: `states` are the step container's
    states the pod GETs return in turn (the last repeats; None is a 404),
    `log` is its step log, `pods` whether the list has it."""
    requests = []
    states = ["terminated"]
    log = ""
    pods = True
    dind = None

    def log_message(self, *args):
        pass

    def send(self, code, data):
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        FakeLiveKube.requests.append(self.path)
        meta = {"name": "run-ci-pod", "namespace": "ci-test", "creationTimestamp": "2026-12-15T00:00:01Z"}
        if "/log" in self.path:
            return self.send(200, FakeLiveKube.log.encode())
        if "labelSelector" in self.path:
            items = [{"metadata": meta}] if FakeLiveKube.pods else []
            return self.send(200, json.dumps({"items": items}).encode())
        state = FakeLiveKube.states[0]
        if len(FakeLiveKube.states) > 1:
            FakeLiveKube.states = FakeLiveKube.states[1:]
        if state is None:
            return self.send(404, b"{}")
        step = {"terminated": {"exitCode": 0, "reason": "Completed"}} if state == "terminated" else {state: {}}
        status = {"containerStatuses": [{"name": "step-run", "state": step}]}
        if FakeLiveKube.dind:
            status["initContainerStatuses"] = [{"name": "sidecar-dind", "state": {"terminated": FakeLiveKube.dind}}]
        self.send(200, json.dumps({"metadata": meta, "status": status}).encode())


class LiveReportTest(unittest.TestCase):
    def setUp(self):
        FakeGitHub.requests = []
        FakeGitHub.status = 201
        FakeLiveKube.requests = []
        FakeLiveKube.states = ["terminated"]
        FakeLiveKube.pods = True
        FakeLiveKube.dind = None
        self.kube = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeLiveKube)
        threading.Thread(target=self.kube.serve_forever, daemon=True).start()
        self.server = http.server.HTTPServer(("127.0.0.1", 0), FakeGitHub)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.sa = tempfile.mkdtemp()
        for name, content in (("token", "tok\n"), ("namespace", "ci-test\n")):
            with open(os.path.join(self.sa, name), "w") as f:
                f.write(content)

    def tearDown(self):
        self.server.shutdown()
        self.kube.shutdown()

    def follow(self, log, **env):
        FakeLiveKube.log = log
        env = dict(
            os.environ,
            CI_REPO="owner/repo",
            CI_REVISION="abc123",
            CI_PIPELINERUN="run",
            CI_SERVICEACCOUNT_DIR=self.sa,
            CI_KUBE_API_URL=f"http://127.0.0.1:{self.kube.server_port}",
            CI_GITHUB_API_URL=f"http://127.0.0.1:{self.server.server_port}",
            CI_REPORT_POLL_SECONDS="0.05",
            **env,
        )
        result = subprocess.run([sys.executable, SCRIPT, "follow"], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result, [json.loads(r[2]) for r in FakeGitHub.requests]

    def test_an_empty_details_url_is_left_out_so_github_takes_the_check_run(self):
        # The live report's pod can start before Pipelines-as-Code adds the log-url annotation.
        result, posted = self.follow(LIVE_ONE_STAGE, DETAILS_URL="")
        self.assertEqual([b["name"] for b in posted], ["stage: unit"])
        self.assertNotIn("details_url", posted[0])
        self.assertNotIn("not created", result.stderr)

    def test_a_dashboard_link_is_kept(self):
        url = "https://tekton.example/#/namespaces/ci-test/pipelineruns/run"
        _, posted = self.follow(LIVE_ONE_STAGE, DETAILS_URL=url)
        self.assertEqual(posted[0]["details_url"], url)

    def test_each_ended_stage_gets_its_check_run_and_forged_lines_are_ignored(self):
        log = "\n".join([
            "Cloning",
            f"::: ci-stages {NONCE} start",
            f"::: ci-stages {NONCE} stages unit lint",
            "==================== stage unit: passed in 50s ====================",
            # A nested ci-stages in a stage's log: its own nonce, ignored.
            f"::: ci-stages {OTHER} start",
            f"::: ci-stages {OTHER} stage lint passed 1 2",
            f"::: ci-stages {NONCE} stage unit passed 1796207467 1796207517",
            f"::: ci-stages {NONCE} stage lint failed 1796207467 1796207478",
            f"::: ci-stages {NONCE} stage cleanup passed 1796207520 1796207530",
            "",
        ])
        _, posts = self.follow(log, CI_REPORT_POD_APPEAR_SECONDS="5")
        self.assertEqual([(p["name"], p["conclusion"]) for p in posts],
                         [("stage: unit", "success"), ("stage: lint", "failure"), ("stage: cleanup", "success")])
        self.assertEqual(posts[0]["output"]["title"], "unit passed in 50s")
        self.assertEqual(posts[0]["started_at"], "2026-12-02T10:31:07Z")
        self.assertEqual(posts[0]["head_sha"], "abc123")
        self.assertIn("newer check run", posts[1]["output"]["summary"])

    def test_a_failed_stage_carries_its_failing_tests_and_log_end(self):
        log = "\n".join([
            f"::: ci-stages {NONCE} start",
            f"::: ci-stages {NONCE} stages unit lint",
            f"::: ci-stages {NONCE} log unit",
            "==================== stage unit: FAILED after 9s ====================",
            "start of the log",
            # A nested ci-stages in the stage's log: its lines are log text.
            f"::: ci-stages {OTHER} start",
            f"::: ci-stages {OTHER} log inner",
            "==================== stage inner: FAILED after 1s ====================",
            f"::: ci-stages {OTHER} stage inner failed 1 2",
            "::: memory during unit: total 1 MiB",
            "--- FAIL: TestGo (0.00s)",
            *["x" * 99] * 700,
            "end of the log",
            f"::: ci-stages {NONCE} stage unit failed 1796207467 1796207476",
            f"::: ci-stages {NONCE} stage lint failed 1796207467 1796207478",
            "",
        ])
        _, posts = self.follow(log)
        self.assertEqual([(p["name"], p["conclusion"]) for p in posts], [("stage: unit", "failure"), ("stage: lint", "failure")])
        unit, lint = posts
        self.assertIn("are below", unit["output"]["summary"])
        text = unit["output"]["text"]
        self.assertLessEqual(len(text), 65535)
        self.assertTrue(text.startswith("--- FAIL: TestGo (0.00s)\n---\nxxx"), text[:200])
        self.assertNotIn("start of the log", text)
        self.assertTrue(text.endswith("end of the log"), text[-200:])
        self.assertNotIn("memory during", text)
        self.assertNotIn("stage unit: FAILED", text)
        # Without a printed log (lint), the check run says the report follows.
        self.assertIn("newer check run", lint["output"]["summary"])
        self.assertNotIn("text", lint["output"])

    def test_a_running_step_is_followed_until_it_ends(self):
        FakeLiveKube.states = ["waiting", "running", "running", "terminated"]
        log = f"::: ci-stages {NONCE} start\n::: ci-stages {NONCE} stages unit\n::: ci-stages {NONCE} stage unit passed 1 2\n"
        _, posts = self.follow(log)
        self.assertEqual(len(posts), 1)  # read twice, posted once
        self.assertTrue(any("follow=true" in path for path in FakeLiveKube.requests), FakeLiveKube.requests)

    def test_a_dead_pod_reports_the_stages_that_never_ended(self):
        FakeLiveKube.dind = {"exitCode": 137, "reason": "OOMKilled"}
        log = f"::: ci-stages {NONCE} start\n::: ci-stages {NONCE} stages unit sim\n::: ci-stages {NONCE} stage unit failed 1 9\n"
        _, posts = self.follow(log)
        self.assertEqual([(p["name"], p["conclusion"]) for p in posts],
                         [("stage: unit", "failure"), ("stage: sim", "failure")])
        self.assertIn("sidecar-dind: OOMKilled (exit 137)", posts[1]["output"]["title"])

    def test_a_deleted_pod_cancels_the_stages_that_never_ended(self):
        FakeLiveKube.states = ["running", None]
        log = f"::: ci-stages {NONCE} start\n::: ci-stages {NONCE} stages unit sim\n::: ci-stages {NONCE} stage unit passed 1 9\n"
        _, posts = self.follow(log)
        self.assertEqual([(p["name"], p["conclusion"]) for p in posts],
                         [("stage: unit", "success"), ("stage: sim", "cancelled")])

    def test_no_token_or_no_pod_reports_nothing_and_passes(self):
        os.remove(os.path.join(self.sa, "token"))
        result, posts = self.follow("")
        self.assertIn("ci-report", result.stdout)
        self.assertEqual(posts, [])
        with open(os.path.join(self.sa, "token"), "w") as f:
            f.write("tok\n")
        FakeLiveKube.pods = False
        result, posts = self.follow("", CI_REPORT_POD_APPEAR_SECONDS="0")
        self.assertIn("no ci pod", result.stdout)
        self.assertEqual(posts, [])


if __name__ == "__main__":
    unittest.main()
