"""Attach a verified engineering correction to its original On-call incident."""

from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3

from environment import load_json, write_json
from patrol import connect, incidents


SCOPE_FIELDS = ("instance", "service", "incident_id")
TURN_ID = re.compile(r"[a-f0-9]{32}")


def incident_binding(run, instance, record, branch):
    observation = json.loads(record["observation"])
    return {
        "run": run.name,
        "instance": instance,
        "service": observation["service"],
        "incident_id": record["incident_id"],
        "environment_id": observation["environment_id"],
        "incident_session_id": record["session_id"],
        "incident_report_item_id": record["report_item_id"],
        "branch_session_id": branch["session_id"],
        "branch_report_item_id": branch["report_item_id"],
        "parent_sha256": record["skill_sha256"],
    }


def correction_scope(run, context, previous_turn, skill_sha256):
    """Resolve the scope from the patrol record, never from the correction text."""
    incident_id = context.get("incident_id")
    if not incident_id or not re.fullmatch(r"lab-[a-z]+-[a-f0-9]{12}", incident_id):
        raise ValueError("请在当前事故的调查中提交纠正。")
    if previous_turn is None or any(
            not context.get(key) or context[key] != previous_turn.get("context", {}).get(key)
            for key in SCOPE_FIELDS):
        raise ValueError("请先在同一会话调查该事故，再提交纠正。")

    worker = run / "patrols" / context["instance"]
    with closing(connect(worker, readonly=True)) as db:
        record = next((item for item in incidents(db, context["service"])
                       if item["incident_id"] == incident_id), None)
    if record is None or record["skill_sha256"] != skill_sha256:
        raise ValueError("这段对话的 Skill 与原事故不一致，请打开原事故重新调查。")
    path = worker / "pages" / incident_id / "investigation.json"
    branch = load_json(path)
    scope = incident_binding(run, context["instance"], record, branch)
    if (branch.get("source_session_id") != scope["incident_session_id"]
            or branch.get("source_report_item_id") != scope["incident_report_item_id"]
            or branch.get("skill_sha256") != skill_sha256
            or any(branch.get(key) != scope[key] for key in ("incident_id", "service", "environment_id"))):
        raise ValueError("未找到这起事故的有效调查报告。")
    return scope


def _evidence(scope, rows):
    calls = {}
    source = f"{scope['run']}/{scope['instance']}"
    history = None
    diagnostic = []

    for row in rows:
        if row["role"] == "assistant":
            calls.update((call["id"], call["function"]["name"]) for call in row.get("tool_calls") or [])
            continue
        if row["role"] != "tool":
            continue
        name = calls.get(row.get("tool_call_id"))
        if name not in {"incident_history", "service_metrics", "request_logs"}:
            continue
        payload = json.loads(row["content"])
        if not isinstance(payload, dict):
            continue
        if name == "incident_history":
            for item in payload.get("incidents", []):
                observation = item.get("observation", {})
                if (item.get("source") == source and item.get("incident_id") == scope["incident_id"]
                        and item.get("session_id") == scope["incident_session_id"]
                        and item.get("report_item_id") == scope["incident_report_item_id"]
                        and item.get("skill_sha256") == scope["parent_sha256"]
                        and observation.get("environment_id") == scope["environment_id"]
                        and observation.get("service") == scope["service"]):
                    history = {"tool": name, "item_id": row["id"]}
            continue

        data = payload.get("readings" if name == "service_metrics" else "logs", [])
        matching = [item for item in data if not item.get("error") and all(
            item.get(key) == scope[key] for key in ("instance", "service", "environment_id"))]
        if name == "service_metrics" and matching:
            fields = ("status", "requests", "error_rate", "p95_ms", "window_start", "window_end")
            facts = {key: matching[0][key] for key in fields if key in matching[0]}
        elif name == "request_logs" and matching:
            fields = ("id", "status", "time", "upstream_service", "upstream_status")
            facts = [{key: entry[key] for key in fields if key in entry}
                     for entry in matching[0].get("entries", [])[-8:]]
        else:
            continue
        if facts:
            diagnostic.append({"tool": name, "item_id": row["id"], "facts": facts})
    return [history, *diagnostic] if history and diagnostic else []


def record_correction(run, scope, meta, turn, previous_turn, rows, prompt):
    """Retain only an explicit correction with matching native tool receipts."""
    inputs = [row for row in rows if row["role"] == "user" and row.get("content") == prompt]
    evidence = _evidence(scope, rows)
    if len(inputs) != 1 or not evidence:
        return "needs_evidence"
    input_item_id = inputs[0]["id"]
    answer_item_id = rows[-1]["id"]
    if not (previous_turn["report_item_id"] < input_item_id < answer_item_id
            and all(input_item_id < item["item_id"] < answer_item_id for item in evidence)):
        return "needs_evidence"

    path = run / "conversation-inbox" / f"{turn['id']}.json"
    path.parent.mkdir(exist_ok=True)
    write_json(path, {
        "status": "recorded",
        **scope,
        "turn_id": turn["id"],
        "conversation_id": meta["id"],
        "session_id": meta["session_id"],
        "initial_report_item_id": previous_turn["report_item_id"],
        "input_item_id": input_item_id,
        "answer_item_id": answer_item_id,
        "question": turn["question"],
        "answer": rows[-1]["content"],
        "evidence": evidence,
        "mode": meta["mode"],
        "recorded_at": turn["finished_at"],
    })
    return "recorded"


def _valid_turn(turn, binding):
    return (
        turn.get("status") == "recorded"
        and all(turn.get(key) == value for key, value in binding.items())
        and isinstance(turn.get("question"), str)
        and bool(turn["question"].strip())
        and isinstance(turn.get("answer"), str)
        and bool(turn["answer"].strip())
        and isinstance(turn.get("session_id"), str)
        and turn["session_id"] not in (binding["incident_session_id"], binding["branch_session_id"])
        and type(turn.get("initial_report_item_id")) is int
        and type(turn.get("input_item_id")) is int
        and type(turn.get("answer_item_id")) is int
        and turn["initial_report_item_id"] < turn["input_item_id"] < turn["answer_item_id"]
        and _valid_evidence(turn)
    )


def _valid_evidence(turn):
    evidence = turn.get("evidence")
    if not isinstance(evidence, list):
        return False
    tools = set()
    for item in evidence:
        if (not isinstance(item, dict) or not isinstance(item.get("tool"), str)
                or type(item.get("item_id")) is not int
                or not turn["input_item_id"] < item["item_id"] < turn["answer_item_id"]):
            return False
        tools.add(item["tool"])
    return "incident_history" in tools and bool(tools & {"service_metrics", "request_logs"})


def _read_receipt(run, path):
    inbox = run / "conversation-inbox"
    if (not path.resolve().is_relative_to(inbox.resolve()) or not inbox.resolve().is_relative_to(run.resolve())
            or path.suffix != ".json" or not TURN_ID.fullmatch(path.stem)):
        raise ValueError("Correction is outside this run's inbox")
    raw = path.read_bytes()
    turn = json.loads(raw)
    if not isinstance(turn, dict) or turn.get("turn_id") != path.stem:
        raise ValueError("Correction does not match its receipt")
    return turn, sha256(raw).hexdigest()


def _native_receipt_matches(run, turn, binding):
    """Recheck the recorded input, reply and tool receipts in the same native Session."""
    from workbench_chat import PREFIX

    identifier = turn.get("conversation_id")
    if not isinstance(identifier, str) or not TURN_ID.fullmatch(identifier):
        return False
    directory = run.parent.parent / "chat"
    database = directory / identifier / "hermes" / "state.db"
    if not database.resolve().is_relative_to(directory.resolve()) or not database.is_file():
        return False
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = [dict(row) for row in db.execute(
            "SELECT id, role, content, tool_name, tool_call_id, tool_calls FROM messages "
            "WHERE session_id=? AND id BETWEEN ? AND ? ORDER BY id",
            (turn["session_id"], turn["initial_report_item_id"], turn["answer_item_id"]),
        )]
    for row in rows:
        row["tool_calls"] = json.loads(row["tool_calls"] or "[]")
    if not rows or rows[0]["id"] != turn["initial_report_item_id"] or rows[0]["role"] != "assistant":
        return False
    if (rows[-1]["id"] != turn["answer_item_id"] or rows[-1]["role"] != "assistant"
            or rows[-1]["content"] != turn["answer"]):
        return False
    current = [row for row in rows if row["id"] >= turn["input_item_id"]]
    if not current or current[0]["id"] != turn["input_item_id"] or current[0]["role"] != "user":
        return False
    metadata = current[0]["content"].partition("\n")[0]
    if not metadata.startswith(PREFIX):
        return False
    metadata = json.loads(metadata.removeprefix(PREFIX))
    return (
        metadata.get("correction") is True and metadata.get("question") == turn["question"]
        and all(metadata.get("context", {}).get(key) == binding[key] for key in SCOPE_FIELDS)
        and _evidence(binding, current) == turn["evidence"]
    )


def matching_turn(run, entry):
    """Select the latest matching correction after the patrol has verified recovery."""
    record = entry["record"]
    if record.get("recovered_inspection_id") is None:
        return None
    instance = entry["instance"]
    inbox = run / "conversation-inbox"
    if not inbox.is_dir():
        return None
    path = run / "patrols" / instance / "pages" / record["incident_id"] / "investigation.json"
    try:
        binding = incident_binding(run, instance, record, load_json(path))
    except (OSError, ValueError, KeyError, TypeError):
        return None

    matches = []
    for path in inbox.glob("*.json"):
        try:
            turn, digest = _read_receipt(run, path)
            if (_valid_turn(turn, binding) and type(turn.get("recorded_at")) in (int, float)
                    and _native_receipt_matches(run, turn, binding)):
                matches.append((turn["recorded_at"], path, turn, digest))
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
            continue
    if not matches:
        return None
    _, path, turn, digest = max(matches, key=lambda item: (item[0], item[1].name))
    return {"path": str(path), "sha256": digest, "turn_id": turn["turn_id"], "session_id": turn["session_id"],
            "input_item_id": turn["input_item_id"], "answer_item_id": turn["answer_item_id"],
            "recovered_inspection_id": record["recovered_inspection_id"]}


def read_turn(run, instance, reference, record, branch):
    turn, digest = _read_receipt(run, Path(reference["path"]))
    binding = incident_binding(run, instance, record, branch)
    if (digest != reference["sha256"] or record.get("recovered_inspection_id") is None
            or reference.get("recovered_inspection_id") != record["recovered_inspection_id"]
            or any(turn.get(key) != reference.get(key) for key in (
                "turn_id", "session_id", "input_item_id", "answer_item_id"))
            or not _valid_turn(turn, binding) or not _native_receipt_matches(run, turn, binding)):
        raise ValueError("The engineer correction no longer matches the original investigation and recovery")
    return {key: turn[key] for key in (
        "turn_id", "session_id", "initial_report_item_id", "input_item_id", "answer_item_id",
        "question", "answer", "evidence", "mode",
    )} | {"recovered_inspection_id": record["recovered_inspection_id"]}
