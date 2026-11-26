"""Rehearse a recovery worker crash using the local On-call payment service."""

import argparse
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from urllib.error import URLError

import recovery_resume
from recovery_resume import HERE, Lease, LeaseLost, IncidentRuntime, RecoveryStore, recovery_progress
from environment import get_snapshot, load_json, probe_service, read_changes, write_json
from implementation import REFERENCE
from workbench import Workbench


EXIT_AFTER_TOOL = 75
LEASE_SECONDS = 2
INSTANCE, SERVICE = "instance-a", "payments"


def _first_worker(root, incident):
    """Use the ordinary approval entry point in a disposable worker process."""
    original = recovery_resume.execute_recovery

    def exit_after_tool(root, request, approval):
        return original(root, request, approval, lease_seconds=LEASE_SECONDS,
                        after_tool_receipt=lambda: os._exit(EXIT_AFTER_TOOL))

    recovery_resume.execute_recovery = exit_after_tool
    bench = Workbench(root, REFERENCE)
    request = bench.recovery_snapshot(incident)
    body = {key: request[key] for key in ("source", "incident_id", "operation", "scope", "environment_id")}
    bench.approve_recovery({**body, "confirmed": True})


def _wait(label, check, *, seconds=100):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            found = check()
        except (OSError, RuntimeError, ValueError, KeyError, URLError, sqlite3.Error):
            found = None
        if found:
            return found
        time.sleep(.25)
    raise RuntimeError(f"Timed out waiting for {label}")


def _incident_report(bench, source, run_id):
    pages = bench.root / "runs" / run_id / "patrols" / INSTANCE / "pages"
    for path in sorted(pages.glob("lab-payments-*/page.json")):
        request = bench.request_recovery({"source": source, "incident_id": path.parent.name})
        if request:
            return request
    return None


def _stale_owner_is_rejected(root, request, original):
    first = original["events"][0]
    store = RecoveryStore(root / "recovery/continuations.sqlite3")
    try:
        store.begin(Lease(request["operation"], first["owner"], first["epoch"]))
    except LeaseLost:
        return True
    return False


def rehearse(root):
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=False)
    ledger = root / "recovery/incidents.sqlite3"
    with Workbench(root, REFERENCE) as bench:
        run = bench.start_agent()["run_id"]
        _wait("running Agent", lambda: bench.agent_status() == "running")
        environment = root / "environments" / INSTANCE
        _wait("healthy HTTP traffic", lambda: get_snapshot(environment, SERVICE)["requests"] >= 10)
        bench.action({"action": "fault", "instance": INSTANCE, "service": SERVICE, "mode": "on"})
        request = _wait("a persisted Hermes investigation and an on-call page",
                        lambda: _incident_report(bench, f"{run}/{INSTANCE}", run))
        incident, operation = request["incident_id"], request["operation"]
        print(f"Hermes paged {incident}; starting its approved recovery worker", flush=True)
        command = "from recovery_rehearsal import _first_worker; from pathlib import Path; import sys; " \
                  "_first_worker(Path(sys.argv[1]), sys.argv[2])"
        child = subprocess.run([sys.executable, "-B", "-c", command, str(root), incident], cwd=HERE, timeout=30)
        if child.returncode != EXIT_AFTER_TOOL:
            raise RuntimeError(f"Worker A exited {child.returncode}, expected the interruption after the tool receipt")
        before = recovery_progress(root, request)
        tool_path = environment / "recovery-receipts" / f"{operation}.json"
        if not (before["intent"] and before["receipt"] is None and tool_path.is_file()
                and IncidentRuntime(ledger).report()["incidents"][0]["state"] == "APPROVED"):
            raise RuntimeError("Worker A must exit with only the tool receipt durable")
        time.sleep(LEASE_SECONDS)
        result = subprocess.run([sys.executable, "-B", str(HERE / "recovery_resume.py"),
                                 "--state", str(root), "--incident", incident], check=True, text=True,
                                capture_output=True, timeout=25)
        after = json.loads(result.stdout)
        changes = [row for row in read_changes(environment) if row.get("operation") == operation]
        probe = probe_service(environment, SERVICE, environment_id=request["environment_id"])
        old_rejected = _stale_owner_is_rejected(root, request, before)
        if (after["owner_epoch"] != before["owner_epoch"] + 1 or after["checkpoint"] != before["checkpoint"]
                or before["events"][0]["pid"] == after["events"][-1]["pid"]
                or after["events"][-1]["kind"] != "tool_receipt_reconciled"
                or after["receipt"]["effect"] != load_json(tool_path)["effect"] or len(changes) != 1
                or probe["http_status"] != 200 or not old_rejected):
            raise RuntimeError("Takeover failed to prove a single effect on the same incident")
        receipt = {"operation": operation, "incident": incident, "before": before, "after": after,
                   "worker_exit": child.returncode, "stale_owner_rejected": old_rejected,
                   "execution_count": len(changes), "service_probe": probe,
                   "tool_receipt": str(tool_path.relative_to(root)), "status": "awaiting_verification"}
        output = root / "recovery-rehearsal.json"
        write_json(output, receipt)
        print(f"Takeover verified: {output}", flush=True)
        worker = bench.sources()[request["source"]]
        _wait("two independent clean windows after the recovery", lambda: next((row for row in
                 bench.incident_snapshot(request["source"], worker)
                 if row["incident_id"] == incident and row["recovery"]["runtime_state"] == "CLOSED"), None), seconds=105)
        verification = bench.recovery_snapshot(incident)["verification"]
        write_json(output, {**receipt, "status": "closed", "verification": verification})
        print(f"Recovery closed: {output}", flush=True)
        return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="An unused directory for the isolated rehearsal")
    args = parser.parse_args()
    rehearse(args.out)


if __name__ == "__main__":
    main()
