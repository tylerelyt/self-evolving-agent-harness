"""Exercise a local Skill rollout through independent grading, HTTP admission and rollback."""

import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "patrol"))

from environment import inject_fault, load_json, probe_service, read_alert, write_json
from fleet import TARGETS, process, wait_for_metrics
from fleet_eval import CASES
from patrol import model_connection
from rollout_controller import ReleaseController
from rollout_service import TaskService, package_dir, run_worker, serve_tasks
from skillclaw_evolve import release


FIXTURES = {case.name: case for case in CASES}
HEALTHY = "not-reproduced"
HTTP = build_opener(ProxyHandler({}))


def new_alert(environment, service, case):
    """Prepare an existing fault case and wait for the environment's monitor."""
    scope = load_json(environment / "environment-scope.json")["environment_id"]
    # Reset the existing simulator's intermittent probe counter on this service.
    inject_fault(environment, service, "off", actor="lab-rollout-fixture")
    if probe_service(environment, service, environment_id=scope)["http_status"] != 200:
        raise RuntimeError("Expected a healthy target before starting a lab incident")
    after = time.time()
    mode = "intermittent" if case == "intermittent" else "on"
    inject_fault(environment, service, mode, actor="lab-rollout-fixture")
    seen = set()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        alert = read_alert(environment, service, seen_ids=seen, environment_id=scope)
        if alert is not None:
            if alert["emitted_at"] >= after:
                if case == HEALTHY:
                    inject_fault(environment, service, "off", actor="lab-rollout-fixture")
                return alert
            seen.add(alert["incident_id"])
        time.sleep(.1)
    raise RuntimeError(f"No monitor alert for {service} on {scope}")


def distribute(root, skill, digest):
    delivery = release(root / "skillhub", Path(skill), digest, {
        alias: package_dir(root, alias, digest) for alias in TARGETS
    })
    return delivery


def readiness(root, environments, candidate):
    evidence = {}
    for alias, service in TARGETS.items():
        env = environments[alias]
        alert = new_alert(env, service, HEALTHY)
        outcome = run_worker(root, env, {
            "request_id": uuid4().hex, "instance": alias, "service": service,
            "incident_id": alert["incident_id"], "environment_id": alert["environment_id"],
            "expected_sha256": candidate,
        })
        evidence[alias] = {
            **outcome, "passed": outcome["valid_trace"] and outcome["actual_sha256"] == candidate
            and outcome["probe_http_statuses"] == [200] and outcome["assessment"] == "not_reproduced",
        }
    write_json(root / "readiness.json", evidence)
    return evidence


def http_json(url, body=None):
    request = Request(url, data=json.dumps(body).encode() if body is not None else None,
                      headers={"Content-Type": "application/json"})
    with HTTP.open(request, timeout=65) as response:
        return json.load(response)


class Trial:
    def __init__(self, root, environments, controller, endpoint):
        self.root = root
        self.environments = environments
        self.controller = controller
        self.endpoint = endpoint
        self.rows = []

    def new_unit(self, group, *, former_candidate=False):
        # Select known buckets to exercise both arms with each existing case.
        # This controlled traffic is an architecture rehearsal, not effect inference.
        while True:
            unit_id = uuid4().hex
            assignment = self.controller.assignment(unit_id)
            if assignment["group"] == group and (not former_candidate or assignment["bucket"] < former_candidate):
                return unit_id

    def submit(self, window, group, alias, case, *, keep_fault=False, former_candidate=0):
        env, service = self.environments[alias], TARGETS[alias]
        unit_id = self.new_unit(group, former_candidate=former_candidate)
        alert = new_alert(env, service, case)
        body = {
            "request_id": uuid4().hex, "unit_id": unit_id, "instance": alias, "incident_id": alert["incident_id"],
        }
        url = f"{self.endpoint}/tasks/{body['request_id']}"
        result = http_json(f"{self.endpoint}/tasks", body)
        if http_json(url) != result or result["group"] != group:
            raise RuntimeError("Task lookup changed the original assignment or receipt")
        expected = FIXTURES[case]
        row = {**result, "window": window, "case": case,
               "expected_probe_http_statuses": list(expected.statuses),
               "expected_assessment": expected.assessment, "lookup_url": url,
               "passed": (result["valid_trace"] and result["probe_http_statuses"] == list(expected.statuses)
                          and result["assessment"] == expected.assessment)}
        self.rows.append(row)
        write_json(self.root / "measurements.json", self.rows)
        if not keep_fault:
            inject_fault(env, service, "off", actor="lab-rollout-fixture")
        return row

    def duplicate(self, result):
        body = {key: result[key] for key in ("request_id", "unit_id", "instance", "incident_id")}
        original = load_json(self.root / "tasks" / body["request_id"] / "result.json")
        if http_json(f"{self.endpoint}/tasks", body) != original:
            raise RuntimeError("Retry of an existing task changed its assignment or original outcome")
        return body["request_id"]


def exercise_release(root, candidate):
    from rollout_actions import execute_recovery, reconcile_recovery

    evaluation = candidate["evaluation"]
    if not evaluation["passed"]:
        raise RuntimeError("Independent offline evaluation rejected the candidate")
    stable_sha = evaluation["baseline_sha256"]
    candidate_sha = evaluation["candidate_sha256"]
    evaluation_path = Path(candidate["evaluation_evidence"]).resolve()
    if not evaluation_path.is_relative_to(root):
        # A continuous service hands over a sealed result from its learning directory.
        # Retain the exact bytes alongside the trial's own receipts.
        retained = root / "approved-evidence"
        retained.mkdir()
        suite_bytes = evaluation_path.with_name("frozen-suite.json").read_bytes()
        report_bytes = evaluation_path.read_bytes()
        (retained / "frozen-suite.json").write_bytes(suite_bytes)
        evaluation_path = retained / "evaluation.json"
        evaluation_path.write_bytes(report_bytes)
    approval = {
        "approved_by": "local-rollout-policy",
        "sha256": candidate_sha, "stable_sha256": stable_sha,
        "suite_sha256": evaluation["suite_sha256"],
        "evaluation_path": str(evaluation_path.relative_to(root)),
        "evaluation_sha256": candidate["evaluation_sha256"],
    }
    write_json(root / "approval.json", approval)
    controller = ReleaseController(root, uuid4().hex, stable_sha)
    environments = {alias: root / "environments" / alias for alias in TARGETS}

    with ExitStack() as stack:
        for env in environments.values():
            env.mkdir(parents=True)
            stack.enter_context(process("environment.py", env, env / "environment.log", "serve"))
        snapshots = wait_for_metrics(environments, lambda _, observation: observation["requests"] >= 10)
        if len({s["environment_id"] for s in snapshots.values()}) != len(environments):
            raise RuntimeError("Both workers must have distinct HTTP environments")
        deployments = {
            "stable": distribute(root, candidate["stable_skill"], stable_sha),
            "candidate": distribute(root, candidate["candidate_skill"], candidate_sha),
        }
        ready = readiness(root, environments, candidate_sha)
        controller.start(approval, ready, deployments["candidate"])
        write_json(root / "deployments.json", deployments)

        endpoint = stack.enter_context(serve_tasks(TaskService(root, environments, controller)))
        print(f"Trial: {endpoint}/tasks (loopback only)", flush=True)
        trial = Trial(root, environments, controller, endpoint)

        trial.submit("initial", "stable", "instance-a", HEALTHY)
        trial.submit("initial", "candidate", "instance-b", HEALTHY)
        paused = controller.decide("initial-partial", trial.rows)
        if paused["status"] != "paused" or paused["reason"] != "insufficient_units":
            raise RuntimeError("Expected evidence to be insufficient for expansion")
        trial.submit("initial", "stable", "instance-b", "intermittent")
        trial.submit("initial", "candidate", "instance-a", "intermittent")
        trial.submit("initial", "stable", "instance-a", "persistent")
        trial.submit("initial", "candidate", "instance-b", "persistent")
        expanded = controller.decide("initial-complete", trial.rows)
        if expanded["status"] != "expanded":
            raise RuntimeError("Expected quality gain within the probe budget to expand the trial")

        trial.submit("expanded", "stable", "instance-b", "persistent")
        trial.submit("expanded", "candidate", "instance-a", "persistent")
        original = trial.submit("expanded", "candidate", "instance-b", "persistent", keep_fault=True)
        if not original["passed"] or original["actual_sha256"] != candidate_sha:
            raise RuntimeError("A candidate recovery requires verified incident evidence")
        operation = execute_recovery(
            root / "executor", environments[original["instance"]], original["incident_id"],
            original["service"], original["request_id"], skill_sha256=original["actual_sha256"],
            session_id=original["session_id"], confirmed=True,
        )
        write_json(root / "operation.json", operation)

        stopped = controller.decide("expanded", [r for r in trial.rows if r["window"] == "expanded"])
        if stopped["status"] != "stopped" or stopped["reason"] != "candidate_probe_budget_guard":
            raise RuntimeError("Expected the observed probe budget to stop candidate routing")
        route = http_json(f"{endpoint}/route")
        if route["candidate_bps"] or route != stopped:
            raise RuntimeError("The task admission route did not apply the stop decision")
        deployments["restored"] = distribute(root, candidate["stable_skill"], stable_sha)
        write_json(root / "deployments.json", deployments)
        duplicate = trial.duplicate(original)

        restored = trial.submit("after-stop", "stable", "instance-a", HEALTHY,
                                former_candidate=expanded["candidate_bps"])
        if (not restored["passed"] or restored["actual_sha256"] != stable_sha
                or restored["session_id"] == original["session_id"]):
            raise RuntimeError("A new session did not prove actual use of the stable Skill")
        reconciliation = reconcile_recovery(
            root / "executor", environments[original["instance"]], operation["operation_id"],
        )
        write_json(root / "reconciliation.json", reconciliation)
        if (operation["executor_receipt"]["status"] != "applied"
                or reconciliation["disposition"] != "no_compensation"
                or reconciliation["operation_id"] != operation["operation_id"]
                or reconciliation["request_id"] != original["request_id"]
                or reconciliation["target_state"]["probe"]["http_status"] != 200):
            raise RuntimeError("The original operation was not verified against the restored target")

    result = {
        "status": "complete", "mode": "local_script_model_and_loopback_http",
        "trial_id": controller.trial_id, "endpoint": endpoint,
        "stable_sha256": stable_sha, "candidate_sha256": candidate_sha,
        "offline": candidate, "approval": "approval.json",
        "deployments": "deployments.json", "readiness": "readiness.json",
        "trial_measurements": "measurements.json", "controller": "controller.json",
        "rollback": {
            "original_request_id": original["request_id"], "idempotent_retry_request_id": duplicate,
            "operation_id": operation["operation_id"], "operation": "operation.json",
            "new_request_id": restored["request_id"], "new_session_id": restored["session_id"],
            "expected_sha256": restored["expected_sha256"], "actual_sha256": restored["actual_sha256"],
            "reconciliation": "reconciliation.json",
        },
    }
    write_json(root / "report.json", result)
    print(f"Report: {root / 'report.json'}", flush=True)
    return result


def run(root):
    from rollout_candidate import prepare_candidate

    print(f"Evidence: {root}", flush=True)
    print("Build the Skill from development archives, then independently grade the frozen cases.", flush=True)
    with model_connection(True) as url:
        candidate = prepare_candidate(root / "offline", {
            "base_url": url, "api_key": "local-fixture", "model": "patrol-fixture",
        })
    return exercise_release(root, candidate)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=HERE / "runtime" / f"rollout-{uuid4().hex[:12]}")
    args = parser.parse_args()
    root = args.out.resolve()
    root.mkdir(parents=True, mode=0o700)
    subprocess.run(["bash", str(HERE.parents[1] / "scripts" / "setup_skillclaw.sh"), "--check"], check=True)
    try:
        run(root)
    except Exception as error:
        write_json(root / "failure.json", {"error": f"{type(error).__name__}: {error}"})
        raise


if __name__ == "__main__":
    main()
