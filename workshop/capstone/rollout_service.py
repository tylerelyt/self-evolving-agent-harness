"""Loopback task admission and isolated capstone worker attempts for a Skill trial."""

from contextlib import closing, contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from threading import Thread
import time
from urllib.parse import urlsplit

from environment import ALERT_SOURCE, load_json, write_json
from fleet import TARGETS, receipt
from hermes_runtime import ONCALL_SKILL
from patrol import connect, incidents


PATROL = Path(__file__).resolve().parent / "patrol" / "patrol.py"
HEX_ID = re.compile(r"[0-9a-f]{32}")


def package_dir(root, instance, digest):
    return root / "receivers" / instance / digest


def run_worker(root, environment, assignment):
    instance = assignment["instance"]
    service = assignment["service"]
    incident_id = assignment["incident_id"]
    expected = assignment["expected_sha256"]
    skill = package_dir(root, instance, expected) / ONCALL_SKILL / "SKILL.md"
    state = root / "workers" / instance / assignment["request_id"]
    state.mkdir(parents=True)
    started = time.monotonic()
    actual = None
    try:
        if sha256(skill.read_bytes()).hexdigest() != expected:
            raise RuntimeError("Worker's synced Skill package differs from the assigned digest")
        with (state / "worker.log").open("w") as log:
            subprocess.run([
                sys.executable, "-B", str(PATROL), "--state", str(state), "run", "--offline",
                "--rounds", "1", "--interval", "0", "--sample", "1", "--service", service, "--oncall",
                "--environment-state", str(environment), "--skill-file", str(skill), "--incident-id", incident_id,
            ], stdout=log, stderr=subprocess.STDOUT, check=True, timeout=45,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        with closing(connect(state, readonly=True)) as db:
            record = next(row for row in incidents(db, service) if row["incident_id"] == incident_id)
        proof = receipt(state, record)
        content = proof["skill"]["content"].encode("utf-8")
        actual = sha256(content).hexdigest()
        probes = proof["probes"]
        report = proof["report"]
        statuses = [p["http_status"] for p in probes]
        # Trace validity is independent of the quality judgement against the lab case.
        valid = (
            actual == proof["skill"]["sha256"] == expected
            and proof["skill"]["success"] is True
            and report["incident_id"] == incident_id and bool(statuses)
            and statuses == report["probe_http_statuses"] and statuses[0] == report["probe_http_status"]
            and all(p["service"] == service and p["environment_id"] == assignment["environment_id"]
                    and record["skill_item_id"] < p["call_item_id"] < p["item_id"] < record["report_item_id"]
                    for p in probes)
            and all(a["item_id"] < b["call_item_id"] for a, b in zip(probes, probes[1:]))
        )
        write_json(state / "native-receipt.json", proof)
        result = {
            "ran": True, "valid_trace": valid, "actual_sha256": actual,
            "probe_http_statuses": statuses, "assessment": report["assessment"],
            "session_id": record["session_id"], "skill_item_id": record["skill_item_id"],
            "report_item_id": record["report_item_id"],
            "native_receipt": str((state / "native-receipt.json").relative_to(root)),
        }
    except (KeyError, OSError, RuntimeError, ValueError, StopIteration,
            sqlite3.Error, subprocess.SubprocessError) as error:
        result = {
            "ran": False, "valid_trace": False, "actual_sha256": actual,
            "probe_http_statuses": [], "assessment": None, "error": str(error),
            "worker_directory": str(state.relative_to(root)),
        }
    return {**assignment, **result, "latency_ms": round((time.monotonic() - started) * 1000, 2)}


class TaskService:
    def __init__(self, root, environments, controller):
        self.root = root
        self.environments = environments
        self.controller = controller
        for name in ("tasks", "units", "incidents"):
            (root / name).mkdir()

    def get(self, request_id):
        if not HEX_ID.fullmatch(request_id):
            raise ValueError("Invalid request ID")
        path = self.root / "tasks" / request_id
        result = path / "result.json"
        return load_json(result if result.is_file() else path / "assignment.json")

    def submit(self, body):
        if not isinstance(body, dict) or set(body) != {"request_id", "unit_id", "instance", "incident_id"}:
            raise ValueError("Supply request_id, unit_id, instance and the monitor's incident_id")
        request_id, unit_id = body["request_id"], body["unit_id"]
        if not all(isinstance(key, str) and HEX_ID.fullmatch(key) for key in (request_id, unit_id)):
            raise ValueError("Expected opaque hex IDs for request and incident unit")
        instance, incident_id = body["instance"], body["incident_id"]
        service = TARGETS.get(instance) if isinstance(instance, str) else None
        if not service or not isinstance(incident_id, str) or not re.fullmatch(rf"lab-{service}-[0-9a-f]{{12}}", incident_id):
            raise ValueError("Alert is outside the selected worker's service scope")
        path = self.root / "tasks" / request_id
        if path.exists():
            recorded = self.get(request_id)
            if any(recorded.get(k) != v for k, v in body.items()):
                raise FileExistsError("Request ID is already bound to different inputs")
            return recorded
        unit = self.root / "units" / unit_id
        claim = self.root / "incidents" / incident_id
        if unit.exists() or claim.exists():
            raise FileExistsError("This sampling unit or monitor alert is already assigned")
        environment = self.environments[instance]
        scope = load_json(environment / "environment-scope.json")["environment_id"]
        try:
            alert = load_json(environment / "alerts" / service / f"{incident_id}.json")
        except FileNotFoundError as error:
            raise ValueError("An existing monitor alert is required") from error
        if (alert["environment_id"] != scope or alert["source"] != ALERT_SOURCE
                or alert["incident_id"] != incident_id or alert["service"] != service):
            raise ValueError("Monitor alert does not match the requested environment")
        assignment = {
            **self.controller.assignment(unit_id), **body, "service": service,
            "environment_id": scope, "alert": alert, "transport": "loopback_http",
        }
        path.mkdir(parents=True)
        write_json(path / "assignment.json", assignment)
        for index in (unit, claim):
            write_json(index, {"request_id": request_id})
        result = run_worker(self.root, environment, assignment)
        write_json(path / "result.json", result)
        return result


@contextmanager
def serve_tasks(service):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, value):
            data = json.dumps(value).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            path = urlsplit(self.path).path
            try:
                if path == "/route":
                    self.reply(200, load_json(service.root / "route.json"))
                elif path.startswith("/tasks/"):
                    self.reply(200, service.get(path.removeprefix("/tasks/")))
                else:
                    self.reply(404, {"error": "Unknown route"})
            except (ValueError, FileNotFoundError):
                self.reply(404, {"error": "Unknown task"})

        def do_POST(self):
            if self.path != "/tasks":
                self.reply(404, {"error": "Unknown route"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 4096:
                    raise ValueError("Task body must be between 1 and 4096 bytes")
                self.reply(200, service.submit(json.loads(self.rfile.read(length))))
            except ValueError as error:
                self.reply(400, {"error": str(error)})
            except FileExistsError as error:
                self.reply(409, {"error": str(error)})

        def log_message(self, format, *args):
            pass

    # Serial admission matches the isolated lab's one incident at a time per
    # environment. Each admitted attempt executes in a separate worker process.
    with HTTPServer(("127.0.0.1", 0), Handler) as listener:
        thread = Thread(target=listener.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{listener.server_port}"
        finally:
            listener.shutdown()
            thread.join()
