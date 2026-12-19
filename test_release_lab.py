import json
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor

from release_lab import DEMO_INPUT, request


ROOT = Path(__file__).resolve().parents[1]


class ReleaseLabTests(unittest.TestCase):
    def setUp(self):
        self.lab = subprocess.Popen(
            [sys.executable, "release_lab.py", "serve", "--port", "0"],
            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(self.stop_lab)
        with selectors.DefaultSelector() as selector:
            selector.register(self.lab.stdout, selectors.EVENT_READ)
            self.assertTrue(selector.select(8), "lab did not announce an address")
        self.port = json.loads(self.lab.stdout.readline())["port"]

    def stop_lab(self):
        if self.lab.poll() is None:
            self.lab.send_signal(signal.SIGINT)
        try:
            _, err = self.lab.communicate(timeout=8)
        except subprocess.TimeoutExpired:
            self.lab.kill()
            self.lab.communicate()
            self.fail("lab did not stop cleanly")
        self.assertEqual(self.lab.returncode, 0, err)
        self.assertEqual(err, "")

    def cli(self, command, *args, code=0):
        result = subprocess.run(
            [sys.executable, "release_lab.py", command, "--port", str(self.port), *args],
            cwd=ROOT, capture_output=True, text=True, timeout=12,
        )
        self.assertEqual(result.returncode, code, result.stderr or result.stdout)
        return json.loads(result.stdout)

    def assert_active(self, version):
        self.assertEqual(self.cli("quote"), {"version": version, "total": 21})
        self.assertEqual(self.cli("status")["active"], version)
        self.assertEqual(request(self.port, "/health"), (200, {"ready": True, "version": version}))

    def stages(self, attempt):
        return [(row["stage"], row["ok"]) for row in self.cli("status")["history"]
                if row["attempt"] == attempt]

    def test_success_routes_real_http_to_new_version(self):
        self.assert_active("v1")
        self.assertEqual(self.cli("release", "v2"), {
            "active": "v2", "attempt": 1, "outcome": "released"
        })
        self.assert_active("v2")
        self.assertEqual(self.stages(1), [
            ("start", True), ("candidate-health", True), ("candidate-smoke", True),
            ("promote", True), ("gateway-smoke", True), ("commit", True),
        ])

    def test_unhealthy_candidate_is_never_promoted(self):
        outcome = self.cli("release", "v2", "--mode", "unhealthy", code=2)
        self.assertEqual(outcome["outcome"], "rejected")
        self.assert_active("v1")
        self.assertEqual(self.stages(1), [
            ("start", True), ("candidate-health", False), ("reject", False),
        ])

    def test_healthy_candidate_can_fail_business_smoke_before_promotion(self):
        outcome = self.cli("release", "v2", "--mode", "bad-smoke", code=2)
        self.assertEqual(outcome["outcome"], "rejected")
        self.assert_active("v1")
        self.assertEqual(self.stages(1), [
            ("start", True), ("candidate-health", True), ("candidate-smoke", False),
            ("reject", False),
        ])

    def test_repeated_post_promotion_rollbacks_then_next_valid_release(self):
        self.cli("release", "v2")
        for attempt in (2, 3):
            self.assertEqual(self.cli("release", "v3", "--mode", "bad-after-promote", code=2),
                             {"attempt": attempt, "outcome": "rolled_back", "active": "v2"})
            self.assert_active("v2")
            self.assertEqual(self.stages(attempt), [
                ("start", True), ("candidate-health", True), ("candidate-smoke", True),
                ("promote", True), ("gateway-smoke", False), ("rollback", True),
                ("rollback-smoke", True),
            ])
        self.assertEqual(self.cli("release", "v3")["outcome"], "released")
        self.assert_active("v3")
        self.assertEqual(self.stages(4)[-1], ("commit", True))

    def test_overlapping_cli_releases_are_serialized(self):
        with ThreadPoolExecutor(2) as pool:
            releases = [pool.submit(self.cli, "release", version) for version in ("v2", "v3")]
            outcomes = sorted((r.result() for r in releases), key=lambda x: x["attempt"])
        self.assertEqual([row["attempt"] for row in outcomes], [1, 2])
        self.assertEqual([row["outcome"] for row in outcomes], ["released", "released"])
        self.assert_active(outcomes[-1]["active"])
        journal = self.cli("status")["history"]
        self.assertEqual([row["attempt"] for row in journal], [1] * 6 + [2] * 6)

    def test_same_active_version_rejected_without_restart(self):
        outcome = self.cli("release", "v1", code=2)
        self.assertEqual(outcome, {"active": "v1", "attempt": 1, "outcome": "rejected"})
        self.assertEqual(self.stages(1), [("start", True), ("reject", False)])
        self.assert_active("v1")

    def test_invalid_control_request_leaves_service_unchanged(self):
        for payload in ({"version": "../bad", "mode": "healthy"},
                        {"version": "v2", "mode": "unknown"}, [], {}):
            self.assertEqual(request(self.port, "/release", payload)[0], 400)
        self.assertEqual(request(self.port, "/quote?items=99")[0], 404)
        self.assertEqual(request(self.port, DEMO_INPUT)[1]["total"], 21)
        self.assertEqual(self.cli("status"), {"active": "v1", "history": []})


if __name__ == "__main__":
    unittest.main()
