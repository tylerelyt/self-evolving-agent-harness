"""Resume an approved local recovery in another process using its original operation.

SQLite leases fence the task history on this host. The lab tool records its own
receipt before the worker advances the incident. An uncertain dispatch is never
resent, even after the lease expires.
"""

import argparse
from contextlib import closing, contextmanager
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from uuid import uuid4


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "patrol"))

from environment import SERVICES, _append_change, change_lock, load_json, write_json
from incident_runtime import IncidentRuntime


def _encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _binding(request):
    names = ("incident_id", "operation", "scope", "action", "instance", "environment_id", "service", "source",
             "session_id", "report_item_id", "skill_sha256", "report_sha256", "page_sha256", "fault_generation")
    value = {name: request[name] for name in names}
    incident, service = value["incident_id"], value["service"]
    source = value["source"].split("/")
    fault = value["fault_generation"]
    if (service not in SERVICES or not re.fullmatch(rf"lab-{service}-[0-9a-f]{{12}}", incident)
            or value["operation"] != incident + "-clear-fault" or value["action"] != "clear_lab_fault"
            or value["instance"] not in ("instance-a", "instance-b")
            or len(source) != 2 or source[1] != value["instance"] or source[0] in ("", ".", "..")
            or not value["environment_id"] or value["scope"] != f"{value['instance']}/{value['environment_id']}/{service}"
            or not isinstance(value["session_id"], str) or not value["session_id"]
            or type(value["report_item_id"]) is not int or value["report_item_id"] <= 0
            or not isinstance(fault, dict) or set(fault) != {"inode", "mtime_ns"}
            or any(type(item) is not int or item <= 0 for item in fault.values())
            or any(not re.fullmatch(r"[a-f0-9]{64}", value[name]) for name in ("skill_sha256", "report_sha256", "page_sha256"))):
        raise ValueError("恢复检查点与原事故、操作或 Skill 版本不匹配。")
    return value


def _approved_actor(root, binding, approval):
    if (not approval or approval.get("confirmed") is not True or not approval.get("actor")
            or any(approval.get(key) != binding[key] for key in ("operation", "incident_id", "scope"))):
        raise ValueError("接续需要本次操作的已记录批准。")
    path = root / "recovery" / "incidents.sqlite3"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("""SELECT o.approved_by,o.action,i.skill
            FROM operations o JOIN incidents i ON i.id=o.incident AND i.scope=o.scope
            WHERE o.id=? AND o.incident=? AND o.scope=?""",
                         (binding["operation"], binding["incident_id"], binding["scope"])).fetchone()
    if row != (approval["actor"], binding["action"], binding["skill_sha256"]):
        raise ValueError("恢复台账中的批准或版本与检查点不一致。")
    return approval["actor"]


class LeaseLost(RuntimeError):
    """The worker can no longer advance this operation."""


@dataclass(frozen=True)
class Lease:
    operation: str
    owner: str
    epoch: int


def _store_path(root):
    return Path(root) / "recovery" / "continuations.sqlite3"


class RecoveryStore:
    def __init__(self, path):
        self.path = path
        with self.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS tasks (
                operation TEXT PRIMARY KEY, binding TEXT NOT NULL, actor TEXT NOT NULL,
                owner TEXT, epoch INTEGER NOT NULL, expires_at REAL NOT NULL, intent INTEGER NOT NULL,
                status TEXT NOT NULL, receipt TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS transitions (
                cursor INTEGER PRIMARY KEY AUTOINCREMENT, operation TEXT NOT NULL, kind TEXT NOT NULL,
                owner TEXT NOT NULL, epoch INTEGER NOT NULL, pid INTEGER NOT NULL, recorded_at REAL NOT NULL)""")

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=20)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def event(db, lease, kind):
        db.execute("INSERT INTO transitions(operation,kind,owner,epoch,pid,recorded_at) VALUES(?,?,?,?,?,?)",
                   (lease.operation, kind, lease.owner, lease.epoch, os.getpid(), time.time()))

    def claim(self, binding, actor, *, seconds, allow_dispatch):
        if not 0 < seconds <= 60:
            raise ValueError("恢复租约必须大于 0 且不超过 60 秒。")
        body, operation = _encode(binding), binding["operation"]
        with self.transaction() as db:
            row = db.execute("SELECT * FROM tasks WHERE operation=?", (operation,)).fetchone()
            if row and (row["binding"] != body or row["actor"] != actor):
                raise ValueError("该操作已绑定另一份检查点或批准。")
            if not allow_dispatch and (row is None or not row["intent"]):
                raise ValueError("没有已提交的恢复动作，接续进程不能首次派发。")
            if row and row["receipt"]:
                return None
            now = time.time()
            if row and row["expires_at"] > now:
                raise RuntimeError("另一恢复进程仍持有此操作的租约。")
            lease = Lease(operation, uuid4().hex, row["epoch"] + 1 if row else 1)
            if row:
                db.execute("UPDATE tasks SET owner=?,epoch=?,expires_at=? WHERE operation=?",
                           (lease.owner, lease.epoch, now + seconds, operation))
            else:
                db.execute("INSERT INTO tasks VALUES(?,?,?,?,?,?,0,'ready',NULL)",
                           (operation, body, actor, lease.owner, lease.epoch, now + seconds))
            self.event(db, lease, "lease_claimed")
        return lease

    @staticmethod
    def owned(db, lease):
        row = db.execute("SELECT * FROM tasks WHERE operation=?", (lease.operation,)).fetchone()
        if (not row or (row["owner"], row["epoch"]) != (lease.owner, lease.epoch)
                or row["expires_at"] <= time.time() or row["receipt"]):
            raise LeaseLost("恢复进程已经失去当前代次，禁止写入或再次执行。")
        return row

    def begin(self, lease):
        with self.transaction() as db:
            if self.owned(db, lease)["intent"]:
                raise ValueError("该操作已提交，继续前必须查回执。")
            db.execute("UPDATE tasks SET intent=1,status='pending_reconciliation' WHERE operation=?", (lease.operation,))
            self.event(db, lease, "intent_recorded")

    def complete(self, lease, persist_incident, *, reconciled):
        with self.transaction() as db:
            if not self.owned(db, lease)["intent"]:
                raise ValueError("只有已提交的操作可以登记回执。")
            # Fence the secondary SQLite commit while a replacement cannot claim the lease.
            receipt = persist_incident()
            db.execute("UPDATE tasks SET status='awaiting_verification',receipt=?,expires_at=0 WHERE operation=?",
                       (_encode(receipt), lease.operation))
            self.event(db, lease, "tool_receipt_reconciled" if reconciled else "tool_receipt_recorded")

    def note_unknown(self, lease):
        with self.transaction() as db:
            self.owned(db, lease)
            self.event(db, lease, "tool_receipt_missing")

    def release(self, lease):
        with self.transaction() as db:
            db.execute("UPDATE tasks SET expires_at=0 WHERE operation=? AND owner=? AND epoch=?",
                       (lease.operation, lease.owner, lease.epoch))


def recovery_progress(root, request):
    path = _store_path(root)
    if not path.is_file():
        return None
    binding = _binding(request)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone() is None:
            return None
        operation = binding["operation"]
        row = db.execute("SELECT * FROM tasks WHERE operation=?", (operation,)).fetchone()
        if row is None:
            return None
        if row["binding"] != _encode(binding):
            raise ValueError("恢复请求改变，不能复用旧操作的执行状态。")
        events = [dict(event) for event in db.execute("SELECT * FROM transitions WHERE operation=? ORDER BY cursor", (operation,))]
    return {"status": row["status"], "intent": bool(row["intent"]), "owner_epoch": row["epoch"],
            "checkpoint": binding, "cursor": events[-1]["cursor"], "events": events,
            "receipt": json.loads(row["receipt"]) if row["receipt"] else None}


def execution_intent(root, request):
    progress = recovery_progress(root, request)
    return bool(progress and progress["intent"])


def _tool_receipt_path(environment, operation):
    return environment / "recovery-receipts" / f"{operation}.json"


def _observe_tool_receipt(path, binding, actor):
    try:
        record = load_json(path)
    except FileNotFoundError:
        return None
    effect = record.get("effect")
    if (record.get("binding") != binding or record.get("actor") != actor or not isinstance(effect, dict)
            or effect.get("adapter") != "loopback_http_fault_file" or effect.get("already_clear") is not False
            or effect.get("fault") != f"{binding['service']}.fault" or type(effect.get("cleared_at")) not in (int, float)
            or not math.isfinite(effect["cleared_at"]) or not 0 < effect["cleared_at"] <= time.time()):
        raise ValueError("执行器回执与本次批准的故障、事故或范围不一致。")
    return effect


def _apply_tool(environment, binding, actor, store, lease, receipt_path):
    from fleet import clear_lab_fault

    service = binding["service"]
    flag = environment / f"{service}.fault"
    marker = flag.stat() if flag.is_file() else None
    if marker is None or {"inode": marker.st_ino, "mtime_ns": marker.st_mtime_ns} != binding["fault_generation"]:
        raise ValueError("故障已消失或被重新注入，本次批准不能清除另一代故障。")
    before = "intermittent" if flag.read_text(encoding="utf-8") == "intermittent" else "on"
    store.begin(lease)
    effect = clear_lab_fault(environment, service, binding["environment_id"])
    if effect["already_clear"]:
        raise RuntimeError("故障在提交后、执行前消失，无法确认本次操作已执行。")
    _append_change(environment, {"type": "fault_changed", "environment_id": binding["environment_id"],
                   "service": service, "actor": actor, "before": before, "after": "off",
                   "summary": "本机明确批准后执行实验恢复", "operation": binding["operation"],
                   "incident_id": binding["incident_id"]})
    receipt_path.parent.mkdir(exist_ok=True)
    write_json(receipt_path, {"binding": binding, "actor": actor, "effect": effect})
    return effect


def execute_recovery(root, request, approval, *, allow_dispatch=True, lease_seconds=20, after_tool_receipt=None):
    """Apply once or reconcile the tool receipt. The optional callback is a test seam."""
    from fleet import scoped_observation

    root = Path(root).resolve()
    binding = _binding(request)
    actor = _approved_actor(root, binding, approval)
    store = RecoveryStore(_store_path(root))
    lease = store.claim(binding, actor, seconds=lease_seconds, allow_dispatch=allow_dispatch)
    if lease is None:
        return recovery_progress(root, request)
    environment = root / "environments" / binding["instance"]
    receipt_path = _tool_receipt_path(environment, binding["operation"])
    try:
        # Serialize the adapter query with any in-flight dispatch, even if the old lease expired.
        with change_lock(environment):
            effect = _observe_tool_receipt(receipt_path, binding, actor)
            reconciled = effect is not None
            if reconciled:
                scoped_observation(environment, binding["service"], binding["environment_id"])
            elif not execution_intent(root, request):
                if not allow_dispatch:
                    raise ValueError("接续进程不能首次派发。")
                effect = _apply_tool(environment, binding, actor, store, lease, receipt_path)
                if after_tool_receipt is not None:
                    after_tool_receipt()
            if effect is None:
                store.note_unknown(lease)
            else:
                runtime = IncidentRuntime(root / "recovery" / "incidents.sqlite3")
                store.complete(lease, lambda: runtime.execute(binding["incident_id"], binding["operation"], binding["scope"],
                                                              apply=lambda: effect), reconciled=reconciled)
    finally:
        store.release(lease)
    return recovery_progress(root, request)


def _verify_saved_report(root, request):
    binding = _binding(request)
    run = binding["source"].split("/", 1)[0]
    worker = root / "runs" / run / "patrols" / binding["instance"]
    pages = worker / "pages" / binding["incident_id"]
    if (pages / "investigation.json").resolve() != (root / request["evidence"]).resolve():
        raise ValueError("接续输入没有引用原事故调查报告。")
    for name, key in (("investigation.json", "report_sha256"), ("page.json", "page_sha256")):
        path = (pages / name).resolve()
        if not path.is_relative_to(root) or hashlib.sha256(path.read_bytes()).hexdigest() != binding[key]:
            raise ValueError("接续需要原版本的调查报告和 paging 回执。")
    session_path = (worker / "hermes/state.db").resolve()
    if not session_path.is_relative_to(root):
        raise ValueError("找不到原事故的本地 Session。")
    with closing(sqlite3.connect(session_path.as_uri() + "?mode=ro", uri=True)) as db:
        message = db.execute("SELECT role FROM messages WHERE session_id=? AND id=?",
                             (binding["session_id"], binding["report_item_id"])).fetchone()
    if message != ("assistant",):
        raise ValueError("找不到原事故 Session 的报告 Item。")


def resume_saved_recovery(root, incident_id):
    """Continue an already dispatched operation without obtaining a new approval."""
    root = Path(root).resolve()
    if not re.fullmatch(r"lab-(orders|payments|inventory|notifications)-[0-9a-f]{12}", incident_id):
        raise ValueError("请输入工作台已批准的事故 ID。")
    directory = root / "recovery" / incident_id
    request, approval = (load_json(directory / name) for name in ("request.json", "approval.json"))
    if request["incident_id"] != incident_id:
        raise ValueError("恢复请求不属于所选事故。")
    _verify_saved_report(root, request)
    progress = execute_recovery(root, request, approval, allow_dispatch=False)
    if progress["receipt"]:
        write_json(directory / "execution.json", progress["receipt"])
    return progress


def main():
    parser = argparse.ArgumentParser(description="Resume an already dispatched local on-call recovery")
    parser.add_argument("--state", required=True, type=Path, help="The existing workbench state directory")
    parser.add_argument("--incident", required=True, help="The original lab incident ID")
    args = parser.parse_args()
    try:
        print(_encode(resume_saved_recovery(args.state, args.incident)))
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
