"""Execute and independently reconcile one approved loopback recovery."""

from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
import time

from incident_runtime import IncidentRuntime

PATROL = Path(__file__).resolve().parent / "patrol"
if str(PATROL) not in sys.path:
    sys.path.insert(0, str(PATROL))

from environment import _append_change, change_lock, load_json, probe_service, read_changes, service_address


ACTION = "clear_lab_fault"
APPROVER = "local-rollout-operator"
SERVICES = {"orders", "payments"}


def _read_operation(database, operation_id):
    if not database.is_file():
        return None
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        row = db.execute(
            """SELECT op.*, incident.state AS incident_state
               FROM operations AS op
               JOIN incidents AS incident ON incident.id = op.incident
               WHERE op.id = ?""",
            (operation_id,),
        ).fetchone()
    if row is None:
        return None
    result = dict(row)
    result["receipt"] = json.loads(result["receipt"]) if result["receipt"] else None
    return result


def _fault_generation(flag):
    stat = flag.stat()
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns


def _execution_result(operation_id, row, *, deduplicated):
    receipt = row["receipt"]
    if receipt is None:
        raise ValueError("A previous approval has no committed execution receipt. Reconcile it before acting.")
    effect = receipt["effect"]
    return {
        "operation_id": operation_id,
        "incident_id": row["incident"],
        "request_id": effect["request_id"],
        "approved_by": row["approved_by"],
        "incident_state": row["incident_state"],
        "executor_receipt": receipt,
        "deduplicated": deduplicated,
    }


def execute_recovery(root, environment_state, incident_id, service, request_id, *,
                     skill_sha256, session_id, confirmed):
    """Clear only the approved generation of an existing local persistent fault."""
    if confirmed is not True:
        raise ValueError("This local recovery requires explicit approval")
    if service not in SERVICES:
        raise ValueError("Select an existing rollout lab service")
    if not all(isinstance(value, str) and value for value in (incident_id, request_id, session_id)):
        raise ValueError("Recovery requires the original incident, request and Session IDs")
    if not isinstance(skill_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", skill_sha256) is None:
        raise ValueError("Recovery requires the actual Skill SHA-256")

    root, environment_state = Path(root), Path(environment_state)
    if root.resolve() == environment_state.resolve():
        raise ValueError("Use a separate directory for the executor ledger")
    service_address(environment_state, service)
    environment_id = load_json(environment_state / "environment-scope.json")["environment_id"]
    scope = f"{environment_id}/{service}"
    operation_key = json.dumps([environment_id, service, incident_id, request_id]).encode("utf-8")
    operation_id = "recovery-" + hashlib.sha256(operation_key).hexdigest()
    database = root / "incidents.sqlite3"
    flag = environment_state / f"{service}.fault"
    root.mkdir(parents=True, exist_ok=True)

    # Serialize approval and dispatch, while the environment lock protects the
    # target against stale approvals and concurrent reinjection.
    with change_lock(root):
        prior = _read_operation(database, operation_id)
        if prior is not None:
            result = _execution_result(operation_id, prior, deduplicated=True)
            effect = result["executor_receipt"]["effect"]
            if (effect["session_id"], effect["skill_sha256"]) != (session_id, skill_sha256):
                raise ValueError("That operation ID is bound to a different Session or Skill")
            return result

        with change_lock(environment_state):
            if flag.is_symlink() or not flag.is_file() or flag.read_bytes() != b"":
                raise ValueError("The target does not have an active persistent lab fault")
            generation = _fault_generation(flag)
            before = probe_service(environment_state, service, environment_id=environment_id)
            if before["http_status"] != 503:
                raise ValueError("The assigned environment did not confirm the persistent fault")
        evidence = {
            "request_id": request_id,
            "session_id": session_id,
            "skill_sha256": skill_sha256,
            "observed_before": before,
        }
        runtime = IncidentRuntime(database)
        runtime.observe(
            operation_id + "-observation", incident_id, scope, 1, 1,
            quality="unhealthy", source="local_rollout_recovery", evidence=evidence,
        )
        runtime.start(incident_id, skill_sha256)
        runtime.request_action(incident_id, operation_id, json.dumps(evidence), action=ACTION)
        runtime.approve(incident_id, operation_id, scope, APPROVER)

        def apply():
            with change_lock(environment_state):
                if (flag.is_symlink() or not flag.is_file() or _fault_generation(flag) != generation
                        or load_json(environment_state / "environment-scope.json")["environment_id"] != environment_id):
                    raise ValueError("The approved fault generation or environment changed before dispatch")
                flag.unlink()
                change = _append_change(environment_state, {
                    "type": "fault_changed", "environment_id": environment_id, "service": service,
                    "actor": APPROVER, "before": "on", "after": "off",
                    "summary": "Explicitly approved local rollout recovery",
                    "operation": operation_id, "incident_id": incident_id, "request_id": request_id,
                })
            return {
                **evidence,
                "adapter": "loopback_http_fault_file",
                "environment_id": environment_id,
                "service": service,
                "fault_generation": list(generation),
                "change_id": change["id"],
                "cleared_at": change["time"],
            }

        runtime.execute(incident_id, operation_id, scope, apply=apply)
        return _execution_result(operation_id, _read_operation(database, operation_id), deduplicated=False)


def reconcile_recovery(root, environment_state, operation_id):
    """Read the original executor row and verify the current target independently."""
    database = Path(root) / "incidents.sqlite3"
    state = Path(environment_state)
    result = {
        "operation_id": operation_id,
        "checked_at": time.time(),
        "disposition": "manual_review",
        "compensation_required": None,
    }
    try:
        row = _read_operation(database, operation_id)
        if row is None or not row["receipt"]:
            return {**result, "reason": "No committed receipt for this operation"}
        receipt = row["receipt"]
        result.update(
            incident_id=row["incident"],
            approved_by=row["approved_by"],
            incident_state=row["incident_state"],
            executor_receipt=receipt,
        )
        effect = receipt["effect"]
        environment_id = load_json(state / "environment-scope.json")["environment_id"]
        service = effect["service"]
        if (receipt["operation"] != operation_id or receipt["status"] != "applied"
                or receipt["action"] != row["action"] or row["action"] != ACTION or not row["approved_by"]
                or effect["environment_id"] != environment_id or service not in SERVICES
                or receipt["scope"] != row["scope"] or row["scope"] != f"{environment_id}/{service}"):
            return {**result, "reason": "The receipt does not match the original approved target"}
        changes = read_changes(state, environment_id=environment_id, limit=2048)
        change = next((event for event in changes if event["id"] == effect["change_id"]), None)
        if (change is None or change.get("operation") != operation_id or change.get("after") != "off"
                or change.get("before") != "on" or change.get("service") != service
                or change.get("incident_id") != row["incident"] or change.get("request_id") != effect["request_id"]):
            return {**result, "reason": "The target change ledger does not confirm the executor receipt"}
        with change_lock(state, shared=True):
            flag = state / f"{service}.fault"
            probe = probe_service(state, service, environment_id=environment_id)
            marker_present = flag.exists() or flag.is_symlink()
        result.update(
            request_id=effect["request_id"],
            target_change=change,
            target_state={"fault_marker_present": marker_present, "probe": probe},
        )
        if marker_present or probe["http_status"] != 200:
            return {**result, "reason": "The original target no longer verifies as cleared"}
        return {
            **result,
            "disposition": "no_compensation",
            "compensation_required": False,
            "reason": "The original operation committed and the scoped target independently returned HTTP 200",
        }
    except (OSError, sqlite3.Error, RuntimeError, KeyError, ValueError, TypeError) as exc:
        return {**result, "reason": str(exc)}
