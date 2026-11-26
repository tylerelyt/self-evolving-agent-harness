"""Bounded native OpenViking/Hermes wiring check; all model responses stay local."""

import argparse
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import time
from unittest.mock import patch

import workbench_chat as chat
import workbench_knowledge as knowledge
from environment import get_snapshot, inject_fault, load_json, write_json
from openviking_handoff import runbook_body
from patrol import connect, incidents

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "examples/23-oncall-agent"))
from external_context import scripted_service


@contextmanager
def environment(state):
    state.mkdir(parents=True)
    with (state / "server.log").open("w") as log:
        worker = subprocess.Popen([sys.executable, "-B", str(ROOT / "workshop/capstone/patrol/environment.py"),
                                   "--state", str(state), "serve"], stdout=log, stderr=subprocess.STDOUT,
                                  start_new_session=True)
        try:
            deadline = time.monotonic() + 20
            while True:
                if worker.poll() is not None:
                    raise RuntimeError("The isolated HTTP environment exited")
                try:
                    snapshot = get_snapshot(state, "orders")
                    if snapshot["requests"] >= 10:
                        break
                except (OSError, ValueError, RuntimeError, KeyError):
                    pass
                if time.monotonic() >= deadline:
                    raise RuntimeError("The isolated HTTP environment did not become ready")
                time.sleep(.1)
            yield
        finally:
            if worker.poll() is None:
                os.killpg(worker.pid, signal.SIGTERM)
                try:
                    worker.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(worker.pid, signal.SIGKILL)
                    worker.wait()


def capture_incident(workbench):
    """Use the existing patrol, fork and reviewed Memory path on one real lab fault."""
    from workbench_memory import review

    target = workbench / "environments/instance-a"
    run = workbench / "runs/knowledge-check"
    worker = run / "patrols/instance-a"
    worker.mkdir(parents=True)
    inject_fault(target, "orders", "on", actor="local-knowledge-check")
    command = [sys.executable, "-B", str(ROOT / "workshop/capstone/patrol/patrol.py"),
               "--state", str(worker), "run", "--environment-state", str(target), "--service", "orders",
               "--sample", "1", "--interval", "1", "--oncall", "--page-oncall", "--offline"]
    with (worker / "patrol.log").open("w") as log:
        child = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            deadline = time.monotonic() + 150
            cleared = False
            while True:
                if child.poll() is not None:
                    raise RuntimeError("The isolated incident patrol exited; inspect its patrol.log")
                record = None
                try:
                    with closing(connect(worker, readonly=True)) as db:
                        records = incidents(db, "orders")
                        record = records[0] if len(records) == 1 else None
                except (OSError, sqlite3.Error):
                    pass
                if record:
                    page = worker / "pages" / record["incident_id"] / "page.json"
                    if page.is_file() and not cleared:
                        # This is the explicit, bounded exercise operator action.
                        inject_fault(target, "orders", "off", actor="local-knowledge-check")
                        cleared = True
                    if cleared and record["recovered_inspection_id"] is not None:
                        break
                if time.monotonic() >= deadline:
                    raise RuntimeError("The incident did not complete its investigation and two healthy windows within 150 seconds")
                time.sleep(.25)
        finally:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGINT)
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait()
    result = review(workbench, run, {"instance-a": target}, live=False, incident_id=record["incident_id"])
    if result["published"] != [record["incident_id"]]:
        raise RuntimeError("The real recovered incident was not published by the verified Memory path")
    write_json(workbench / "incident-memory-check.json", {"incident": record, "review": result})
    return record["incident_id"]


def check(out, service_python=None, *, with_incident=False):
    out = Path(out).resolve()
    out.mkdir(parents=True, exist_ok=False)
    workbench = out / "workbench"
    workbench.mkdir()
    write_json(workbench / "workbench.json", {"active_stage": 3})
    with scripted_service(out / "openviking", python=service_python) as endpoint:
        config = {"ONCALL_WORKBENCH_OPENVIKING": "1", "OPENVIKING_ENDPOINT": endpoint,
                  "OPENVIKING_ACCOUNT": "default", "OPENVIKING_USER": "default", "OPENVIKING_API_KEY": ""}
        with patch.dict(os.environ, config), environment(workbench / "environments/instance-a"), \
                environment(workbench / "environments/instance-b"):
            incident_id = capture_incident(workbench) if with_incident else None
            body = runbook_body("orders", "instance-a")
            title, _, content = body.partition("\n\n")
            manual = knowledge.publish_manual(workbench, "instance-a", "orders", title.removeprefix("# "), content,
                                              "workshop/capstone/patrol/openviking_handoff.py:runbook_body")
            state = workbench / "chat/knowledge-check"
            context = {"instance": "instance-a", "service": "orders"}
            if incident_id:
                context["incident_id"] = incident_id
            first = chat.ask(state, workbench, "查阅订单交接手册，再核对当前 HTTP 指标。", context, offline=True)
            second = chat.ask(state, workbench, "在同一调查会话中重新取证，不把旧状态当成当前状态。", context, offline=True)
            view = chat.snapshot(state)
            knowledge_rows = [row for row in view["messages"] if row["role"] == "tool" and row["tool_name"] == "memory_lookup"]
            metric_rows = [row for row in view["messages"] if row["role"] == "tool" and row["tool_name"] == "service_metrics"]
            for row in knowledge_rows:
                receipt = json.loads(row["content"])
                if (not receipt.get("success") or not receipt.get("local_memory", {}).get("success")
                        or [item["uri"] for item in receipt["manuals"]] != [manual["uri"]]
                        or receipt["manuals"][0]["sha256"] != manual["sha256"]):
                    raise RuntimeError("The native Session did not retain the actual scoped handbook")
                if with_incident and ([item["incident_id"] for item in receipt["facts"]] != [incident_id]
                                      or receipt["facts"] != receipt["local_memory"]["facts"]):
                    raise RuntimeError("The same tool receipt did not contain the reviewed real incident fact")
            other = knowledge.combined_lookup(workbench, "instance-b", "orders", [], title.removeprefix("# "))
            if (len(knowledge_rows) != 2 or len(metric_rows) != 2 or first["session_id"] != second["session_id"]
                    or not other["success"] or other["manuals"]):
                raise RuntimeError("Session continuation or cross-environment exclusion failed")
            write_json(out / "publication.json", manual)
            write_json(out / "session.json", view)
            write_json(out / "other-environment.json", other)
            report = {"status": "passed", "mode": "native_hermes_and_openviking_with_local_script_models",
                      "remote_model_requests": 0, "session_id": first["session_id"], "turn_count": 2,
                      "manual_sha256": manual["sha256"], "knowledge_item_ids": [row["id"] for row in knowledge_rows],
                      "fresh_metric_item_ids": [row["id"] for row in metric_rows],
                      "other_environment_manual_count": len(other["manuals"]),
                      "local_fact_count": 1 if with_incident else 0,
                      "source_incident_id": incident_id,
                      "local_fact_note": "One real HTTP incident, native fork, two non-overlapping healthy windows and verified background Memory publication."
                      if with_incident else "This native smoke creates no historical incident. Use --with-incident for the full local fact path."}
    service = load_json(out / "openviking/service.json")
    if service.get("glm_requests") != 0:
        raise RuntimeError("The native service used an unexpected remote model")
    report["service"] = service
    write_json(out / "report.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="New isolated output directory")
    parser.add_argument("--openviking-python", type=Path, help="Pinned service interpreter, or OPENVIKING_PYTHON")
    parser.add_argument("--with-incident", action="store_true", help="Also collect a real incident and publish its verified local Memory; takes two healthy windows")
    args = parser.parse_args()
    try:
        report = check(args.out, args.openviking_python, with_incident=args.with_incident)
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps({key: report[key] for key in ("status", "mode", "session_id", "turn_count", "remote_model_requests")}))


if __name__ == "__main__":
    main()
