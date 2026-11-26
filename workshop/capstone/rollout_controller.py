"""Release decisions for the bounded, loopback-only Skill rollout rehearsal."""

from collections import Counter
from hashlib import sha256
import json
from statistics import mean

from environment import write_json


# Fixed before exposure. These thresholds exercise the controller branches;
# a six-unit rehearsal does not estimate a production treatment effect.
INITIAL_WEIGHT = 2500
EXPANDED_WEIGHT = 5000
MIN_PER_GROUP = 3
MIN_IMPROVEMENT = 0.25
MAX_CANDIDATE_MEAN_PROBES = 1.8
MAX_CASE_MIX_DISTANCE = 0.25


def bucket(trial_id, unit_id):
    key = f"{trial_id}:{unit_id}".encode()
    return int.from_bytes(sha256(key).digest()[:8], "big") % 10_000


def group_metrics(rows):
    completed = [row for row in rows if row["ran"]]
    return {
        "assigned": len(rows),
        "passed": sum(row["passed"] for row in rows),
        "pass_rate": sum(row["passed"] for row in rows) / len(rows) if rows else None,
        "verified_loads": sum(row["actual_sha256"] == row["expected_sha256"] for row in rows),
        "valid_traces": sum(row["valid_trace"] for row in rows),
        "mean_probes": mean(len(row["probe_http_statuses"]) for row in completed) if completed else None,
        "mean_latency_ms": mean(row["latency_ms"] for row in completed) if completed else None,
    }


def case_mix(rows):
    counts = Counter(row.get("case", "unclassified") for row in rows)
    total = len(rows)
    return {case: count / total for case, count in sorted(counts.items())}


def mix_distance(left, right):
    cases = left.keys() | right.keys()
    return sum(abs(left.get(case, 0) - right.get(case, 0)) for case in cases) / 2


class ReleaseController:
    def __init__(self, root, trial_id, stable_sha256):
        self.root = root
        self.trial_id = trial_id
        self.stable = stable_sha256
        self.candidate = None
        self.reference_mix = {}
        self.weight = 0
        self.history = []
        self.update("stable", 0, "initial_stable")

    def update(self, status, weight, reason, **evidence):
        event = {
            "revision": len(self.history) + 1,
            "status": status,
            "before_candidate_bps": self.weight,
            "candidate_bps": weight,
            "reason": reason,
            "trial_id": self.trial_id,
            "stable_sha256": self.stable,
            "candidate_sha256": self.candidate,
            **evidence,
        }
        write_json(self.root / "route.json", event)
        self.weight = weight
        self.history.append(event)
        write_json(self.root / "controller.json", self.history)
        return event

    def approved_evaluation(self, approval):
        root = self.root.resolve()
        report_path = (root / approval["evaluation_path"]).resolve(strict=True)
        suite_path = report_path.with_name("frozen-suite.json").resolve(strict=True)
        if not report_path.is_relative_to(root) or not suite_path.is_relative_to(root):
            raise ValueError("Approval must reference evidence within this rollout")
        report = report_path.read_bytes()
        if sha256(report).hexdigest() != approval["evaluation_sha256"]:
            raise ValueError("Approved evaluation report digest does not match")
        evaluation = json.loads(report)
        suite = suite_path.read_bytes()
        suite_sha = evaluation["suite_sha256"]
        if sha256(suite).hexdigest() != suite_sha or approval["suite_sha256"] != suite_sha:
            raise ValueError("Approved frozen suite digest does not match")
        fixtures = [row["name"] for row in json.loads(suite)["cases"]]
        results = [row["case"] for row in evaluation["cases"]]
        if not fixtures or len(fixtures) != len(set(fixtures)) or fixtures != results:
            raise ValueError("The evaluated cases differ from the frozen suite")
        return evaluation

    def start(self, approval, ready, release):
        try:
            evaluation = self.approved_evaluation(approval)
        except (OSError, ValueError, KeyError, TypeError) as error:
            self.update("blocked", 0, "approval_evidence_mismatch")
            raise RuntimeError(f"Cannot verify rollout approval: {error}") from error
        digest = evaluation["candidate_sha256"]
        receivers = release["receivers"]
        if (not evaluation["passed"] or evaluation["baseline_sha256"] != self.stable
                or approval["stable_sha256"] != self.stable
                or approval["sha256"] != digest or not approval["approved_by"]
                or digest == self.stable or not ready or set(ready) != set(receivers)
                or release["sha256"] != digest
                or any(not row["passed"] or row["actual_sha256"] != digest
                       or receivers[alias]["sha256"] != digest for alias, row in ready.items())):
            self.update("blocked", 0, "offline_or_readiness_gate_failed")
            raise RuntimeError("The approved candidate did not pass both workers' readiness gate")
        self.candidate = digest
        self.reference_mix = case_mix(evaluation["cases"])
        return self.update("trial", INITIAL_WEIGHT, "offline_and_readiness_passed",
                           approval="approval.json", readiness="readiness.json",
                           reference_mix=self.reference_mix)

    def assignment(self, unit_id):
        value = bucket(self.trial_id, unit_id)
        group = "candidate" if value < self.weight else "stable"
        return {
            "trial_id": self.trial_id, "unit_id": unit_id, "group": group, "bucket": value,
            "candidate_bps": self.weight, "route_revision": self.history[-1]["revision"],
            "expected_sha256": self.candidate if group == "candidate" else self.stable,
        }

    def decide(self, window, measurements):
        if not self.weight:
            raise RuntimeError("An inactive trial cannot expand")
        # An enrolled incident has one result in a window. Analyze by assignment
        # first; also retain load mismatches and worker failures as a hard guard.
        if len({row["unit_id"] for row in measurements}) != len(measurements):
            raise ValueError("Duplicate sampling unit in the controller window")
        stable, candidate = ([row for row in measurements if row["group"] == group]
                             for group in ("stable", "candidate"))
        summaries = {"stable": group_metrics(stable), "candidate": group_metrics(candidate)}
        trial = summaries["candidate"]
        control = summaries["stable"]
        mixtures = {"stable": case_mix(stable), "candidate": case_mix(candidate)}
        distances = {
            "stable_to_reference": mix_distance(mixtures["stable"], self.reference_mix),
            "candidate_to_reference": mix_distance(mixtures["candidate"], self.reference_mix),
            "between_groups": mix_distance(mixtures["stable"], mixtures["candidate"]),
        }
        evidence = {
            "window": window,
            "metrics": summaries,
            "case_mix": {"reference": self.reference_mix, **mixtures, "distance": distances},
            "policy": {
                "min_per_group": MIN_PER_GROUP, "min_improvement": MIN_IMPROVEMENT,
                "max_candidate_mean_probes": MAX_CANDIDATE_MEAN_PROBES,
                "max_case_mix_distance": MAX_CASE_MIX_DISTANCE,
            },
            "requests": [row["request_id"] for row in measurements],
        }
        if trial["assigned"] != trial["verified_loads"] or trial["assigned"] != trial["valid_traces"]:
            return self.update("stopped", 0, "candidate_exposure_or_trace_guard", **evidence)
        if trial["mean_probes"] is not None and trial["mean_probes"] > MAX_CANDIDATE_MEAN_PROBES:
            return self.update("stopped", 0, "candidate_probe_budget_guard", **evidence)
        if min(s["assigned"] for s in summaries.values()) < MIN_PER_GROUP:
            return self.update("paused", self.weight, "insufficient_units", **evidence)
        if control["assigned"] != control["verified_loads"] or control["assigned"] != control["valid_traces"]:
            return self.update("paused", self.weight, "invalid_stable_evidence", **evidence)
        if max(distances.values()) > MAX_CASE_MIX_DISTANCE:
            return self.update("paused", self.weight, "scenario_mix_shift", **evidence)
        if trial["pass_rate"] - control["pass_rate"] < MIN_IMPROVEMENT:
            return self.update("paused", self.weight, "insufficient_quality_gain", **evidence)
        return self.update("expanded", EXPANDED_WEIGHT, "quality_and_guards_passed", **evidence)
