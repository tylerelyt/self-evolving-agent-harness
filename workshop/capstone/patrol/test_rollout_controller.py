"""Verify the local rollout gate rejects swapped evidence and shifted samples."""

from hashlib import sha256
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from environment import load_json, write_json

CAPSTONE = Path(__file__).resolve().parents[1]
if str(CAPSTONE) not in sys.path:
    sys.path.insert(0, str(CAPSTONE))

from rollout_controller import EXPANDED_WEIGHT, INITIAL_WEIGHT, ReleaseController


STABLE = "a" * 64
CANDIDATE = "b" * 64
CASES = ("not-reproduced", "intermittent", "persistent")


class RolloutControllerTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        suite = self.root / "frozen-suite.json"
        self.report = self.root / "evaluation.json"
        write_json(suite, {"cases": [{"name": case} for case in CASES]})
        self.suite = suite
        suite_sha = sha256(suite.read_bytes()).hexdigest()
        write_json(self.report, {"passed": True, "baseline_sha256": STABLE, "candidate_sha256": CANDIDATE,
                                 "suite_sha256": suite_sha, "cases": [{"case": case} for case in CASES]})
        self.approval = {
            "approved_by": "local-rollout-policy", "sha256": CANDIDATE, "stable_sha256": STABLE,
            "suite_sha256": suite_sha, "evaluation_path": "evaluation.json",
            "evaluation_sha256": sha256(self.report.read_bytes()).hexdigest(),
        }
        self.ready = {alias: {"passed": True, "actual_sha256": CANDIDATE} for alias in ("a", "b")}
        self.release = {"sha256": CANDIDATE, "receivers": {alias: {"sha256": CANDIDATE} for alias in self.ready}}
        self.controller = ReleaseController(self.root, "test", STABLE)

    def start(self):
        return self.controller.start(self.approval, self.ready, self.release)

    def rows(self, group, cases, *, passed, probes=1):
        digest = CANDIDATE if group == "candidate" else STABLE
        return [
            {
                "case": case, "group": group, "unit_id": f"{group}-{i}", "request_id": f"{group}-{i}",
                "ran": True, "passed": passed, "actual_sha256": digest, "expected_sha256": digest,
                "valid_trace": True, "probe_http_statuses": [200] * probes, "latency_ms": 1.0,
            }
            for i, case in enumerate(cases)
        ]

    def test_edited_report_cannot_open_candidate_route(self):
        self.report.write_bytes(self.report.read_bytes() + b"\n")
        with self.assertRaisesRegex(RuntimeError, "report digest"):
            self.start()
        self.assertEqual(load_json(self.root / "route.json")["reason"], "approval_evidence_mismatch")
        self.assertEqual(self.controller.assignment("new-unit")["expected_sha256"], STABLE)

    def test_replaced_suite_cannot_open_candidate_route(self):
        write_json(self.suite, {"cases": [{"name": "other"}]})
        with self.assertRaisesRegex(RuntimeError, "frozen suite digest"):
            self.start()
        self.assertEqual(self.controller.weight, 0)

    def test_wrong_worker_hash_cannot_open_candidate_route(self):
        self.ready["b"]["actual_sha256"] = STABLE
        with self.assertRaisesRegex(RuntimeError, "readiness gate"):
            self.start()
        self.assertEqual(self.controller.weight, 0)

    def test_apparent_improvement_with_a_shifted_mix_freezes_expansion(self):
        self.start()
        stable = self.rows("stable", CASES, passed=False)
        candidate = self.rows("candidate", ["not-reproduced"] * len(CASES), passed=True)
        decision = self.controller.decide("shifted", stable + candidate)
        self.assertEqual(decision["reason"], "scenario_mix_shift")
        self.assertEqual(decision["candidate_bps"], INITIAL_WEIGHT)
        self.assertEqual(decision["metrics"]["candidate"]["pass_rate"], 1.0)
        self.assertGreater(decision["case_mix"]["distance"]["candidate_to_reference"], 0.6)
        candidate = self.rows("candidate", CASES, passed=True)
        self.assertEqual(self.controller.decide("matched", stable + candidate)["candidate_bps"], EXPANDED_WEIGHT)

    def test_hard_stop_takes_priority_over_shift_and_sample_size(self):
        self.start()
        candidate = self.rows("candidate", ["persistent"], passed=True, probes=2)
        decision = self.controller.decide("budget-violation", candidate)
        self.assertEqual(decision["reason"], "candidate_probe_budget_guard")
        self.assertEqual(decision["candidate_bps"], 0)
        self.assertEqual(self.controller.assignment("new-unit")["expected_sha256"], STABLE)


if __name__ == "__main__":
    unittest.main()
