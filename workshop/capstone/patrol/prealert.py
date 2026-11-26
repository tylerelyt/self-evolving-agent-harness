"""Produce a read-only Hermes advisory from two persisted patrol checkpoints."""

from contextlib import closing
from hashlib import sha256
import json
import math
from pathlib import Path
import uuid

from environment import SERVICES, classify, load_json, read_alert, read_changes
from hermes_runtime import install_oncall_skill, open_sessions, read_oncall_skill, run_turn
from patrol import connect, decode_report, scope


SKILL_NAME = "service-risk-advisory"
EVIDENCE_TOOL = "patrol_risk_evidence"
ADVISORY_PREFIX = "PATROL_RISK_ADVISORY\n"


def _inspection(db, sessions, service, supplied):
    inspection_id = supplied["id"]
    row = db.execute(
        "SELECT * FROM inspections WHERE id = ? AND service = ? AND environment = ? AND region = ?",
        (inspection_id, *scope(service)),
    ).fetchone()
    if row is None:
        raise ValueError("The assigned inspection is missing or belongs to another service")
    row = dict(row)
    if any(supplied.get(key) != row[key] for key in ("id", "session_id", "report_item_id", "turn_id")):
        raise ValueError("The assigned inspection does not match its persisted checkpoint")

    messages = sessions.get_messages(row["session_id"])
    items = {item["id"]: item for item in messages}
    reading = items.get(row["evidence_item_id"])
    report = items.get(row["report_item_id"])
    if not reading or not report or reading["role"] != "tool" or report["role"] != "assistant":
        raise ValueError("The assigned inspection is missing its native Hermes evidence or report")
    call_ids = {call["id"] for item in messages if item["id"] < reading["id"]
                for call in item.get("tool_calls") or [] if call["function"]["name"] == "service_snapshot"}
    observation = json.loads(row["observation"])
    receipt = json.loads(reading["content"])
    receipt.pop("history_available", None)
    output = decode_report(report["content"])
    metrics = ("window_start", "window_end", "error_rate", "p95_ms")
    if (reading.get("tool_call_id") not in call_ids or reading["id"] >= report["id"] or receipt != observation
            or observation["source"] != "live_lab_http_requests" or observation["service"] != service
            or type(observation["requests"]) is not int or observation["requests"] < 10
            or any(type(observation[key]) not in (int, float) or not math.isfinite(observation[key])
                   for key in metrics)
            or not 0 <= observation["error_rate"] <= 1 or observation["p95_ms"] < 0
            or not observation["window_start"] < observation["window_end"] == row["checked_at"]
            or row["status"] != classify(observation) or output.get("status") != row["status"]
            or output.get("summary") != row["summary"]):
        raise ValueError("The saved patrol window does not match its verified Hermes report")
    return {
        **observation,
        "id": f"inspection:{inspection_id}",
        "inspection_id": inspection_id,
        "status": row["status"],
        "session_id": row["session_id"],
        "evidence_item_id": row["evidence_item_id"],
        "report_item_id": row["report_item_id"],
    }


def _ensure_pre_alert(environment_state, service, environment_id):
    active_scope = load_json(environment_state / "environment-scope.json")
    if not environment_id or active_scope["environment_id"] != environment_id:
        raise ValueError("The assigned inspection does not belong to the current environment")
    if read_alert(environment_state, service, environment_id=environment_id):
        raise ValueError("An unresolved external alert already requires On-call triage")


def _evidence(state, environment_state, sessions, service, baseline, current):
    with closing(connect(state, readonly=True)) as db:
        first = _inspection(db, sessions, service, baseline)
        latest = _inspection(db, sessions, service, current)
    environment_id = latest["environment_id"]
    if (first["environment_id"] != environment_id or first["status"] != "healthy"
            or first["window_end"] >= latest["window_end"] or first["inspection_id"] >= latest["inspection_id"]):
        raise ValueError("Require an earlier healthy patrol and a newer window for the same environment")
    _ensure_pre_alert(environment_state, service, environment_id)

    changes = [
        {key: change[key] for key in ("id", "source", "type", "time", "before", "after", "summary")}
        for change in read_changes(environment_state, environment_id=environment_id)
        if change["service"] == service and first["window_end"] < change["time"] <= latest["window_end"]
    ][-8:]
    _, environment, region = scope(service)
    return {
        "scope": {"service": service, "environment_id": environment_id, "environment": environment, "region": region},
        "baseline": first,
        "current": latest,
        "windows_overlap": first["window_end"] > latest["window_start"],
        "changes": changes,
    }


def advisory_decision(evidence):
    baseline, current = evidence["baseline"], evidence["current"]
    changes = evidence["changes"]
    change = changes[-1] if changes else None
    slower = current["p95_ms"] >= 400 and current["p95_ms"] - baseline["p95_ms"] >= 100
    deteriorated = current["error_rate"] > baseline["error_rate"] or slower
    risk = "elevated" if current["status"] == "abnormal" else "watch" if deteriorated else "low"
    action = "observe" if risk == "low" else "collect_readonly_evidence"
    target = None
    if risk != "low" and change:
        before, after = change["before"], change["after"]
        fault_changed = change["type"] == "fault_changed" and after not in ("off", "once") and before != after
        delay_increased = (change["type"] == "demo_delay_changed" and slower
                           and type(before) is int and type(after) is int and 0 <= before < after)
        if fault_changed or delay_increased:
            action = "review_rollback"
            target = change["id"]
    return risk, action, target


def _validate_report(report, evidence):
    risk, action, target = advisory_decision(evidence)
    baseline, current = evidence["baseline"], evidence["current"]
    recommendation = report.get("recommendation")
    citations = report.get("evidence_ids")
    summary = report.get("summary")
    allowed_ids = {baseline["id"], current["id"], *(item["id"] for item in evidence["changes"])}
    if (report.get("risk") != risk
            or not isinstance(summary, str) or not 0 < len(summary.strip()) <= 1000
            or not isinstance(citations, list) or any(not isinstance(item, str) for item in citations)
            or len(citations) != len(set(citations)) or not {baseline["id"], current["id"]} <= set(citations) <= allowed_ids
            or not isinstance(recommendation, dict) or recommendation.get("action") != action
            or recommendation.get("change_id") != target or (target and target not in citations)
            or not isinstance(recommendation.get("detail"), str)
            or not 0 < len(recommendation["detail"].strip()) <= 1000):
        raise ValueError("The Hermes advisory does not match the verified windows and allowed actions")
    return {
        "risk": risk,
        "summary": summary.strip(),
        "evidence_ids": citations,
        "recommendation": {
            "action": action,
            "detail": recommendation["detail"].strip(),
            "approval_required": action == "review_rollback",
            **({"change_id": target} if target else {}),
        },
    }


def assess_risk(state, environment_state, service, baseline, current, options):
    """Use actual Hermes reads to recommend a bounded next step before alerting."""
    if service not in SERVICES:
        raise ValueError("Unknown service for a patrol advisory")
    state, environment_state = Path(state).resolve(), Path(environment_state).resolve()
    session_id = f"patrol-risk-{service}-{uuid.uuid4().hex}"
    prompt = (
        f"{ADVISORY_PREFIX}为 {service} 做一次只读巡检风险评估。先调用 skill_view 读取 {SKILL_NAME}，"
        f"再调用 {EVIDENCE_TOOL} 读取已保存的两次巡检和变更。"
        "按 Skill 的格式只返回一个 JSON 对象，不能写入、调用恢复动作或创建告警。"
    )
    with open_sessions(state) as sessions:
        evidence = _evidence(state, environment_state, sessions, service, baseline, current)
        version = install_oncall_skill(state, name=SKILL_NAME)
        pinned_skill = None

        def load_skill():
            nonlocal pinned_skill
            pinned_skill = read_oncall_skill(version, name=SKILL_NAME)
            return pinned_skill

        def read_evidence():
            if pinned_skill is None:
                return {"error": "Read the assigned advisory Skill first"}
            _ensure_pre_alert(environment_state, service, evidence["scope"]["environment_id"])
            return evidence

        rows, _ = run_turn(sessions, session_id, prompt, {"skill_view": load_skill, EVIDENCE_TOOL: read_evidence},
                           options, skill_name=SKILL_NAME, max_iterations=6)
    calls = {call["id"]: call["function"]["name"] for row in rows for call in row.get("tool_calls") or []}
    receipts = [(calls.get(row["tool_call_id"]), row, json.loads(row["content"]))
                for row in rows if row["role"] == "tool"]
    report = rows[-1] if rows else None
    skill = next(((item, value) for name, item, value in receipts if name == "skill_view" and value == pinned_skill), None)
    measured = next((item for name, item, value in receipts if name == EVIDENCE_TOOL and value == evidence), None)
    if (not skill or not measured or not report or report["role"] != "assistant"
            or not skill[0]["id"] < measured["id"] < report["id"]
            or skill[1]["name"] != SKILL_NAME or skill[1]["sha256"] != version
            or sha256(skill[1]["content"].encode()).hexdigest() != version):
        raise RuntimeError("Hermes did not persist the ordered Skill read, evidence receipt and advisory")
    result = _validate_report(decode_report(report["content"]), evidence)
    _ensure_pre_alert(environment_state, service, evidence["scope"]["environment_id"])
    return {
        "kind": "patrol_risk_advisory",
        "service": service,
        **evidence,
        **result,
        "session_id": session_id,
        "report_item_id": report["id"],
        "evidence_item_id": measured["id"],
        "skill_name": SKILL_NAME,
        "skill_sha256": version,
        "skill_item_id": skill[0]["id"],
    }
