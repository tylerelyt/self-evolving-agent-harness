"""Exercise the incident and native-session boundaries for correction admission."""

from pathlib import Path
from tempfile import TemporaryDirectory
import json
import sqlite3
import unittest

from workbench_chat import PREFIX
from conversation_feedback import (
    correction_scope, incident_binding, matching_turn, read_turn, record_correction,
)
from environment import write_json


class ConversationFeedbackTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.run = root / "runs" / "run-one"
        self.context = {"instance": "instance-a", "service": "inventory",
                        "incident_id": "lab-inventory-0123456789ab"}
        self.observation = {"service": "inventory", "environment_id": "local-env"}
        self.record = {**self.context, "session_id": "original", "report_item_id": 21,
                       "observation": json.dumps(self.observation), "skill_sha256": "a" * 64,
                       "recovered_inspection_id": None}
        self.branch = {"session_id": "fork", "report_item_id": 27}
        self.scope = incident_binding(self.run, "instance-a", self.record, self.branch)
        branch_file = self.run / "patrols" / "instance-a" / "pages" / self.record["incident_id"] / "investigation.json"
        branch_file.parent.mkdir(parents=True)
        write_json(branch_file, self.branch)
        self.previous = {"status": "completed", "context": self.context, "report_item_id": 1}
        self.meta = {"id": "f" * 32, "session_id": "operator-session", "mode": "local-script-model"}
        self.turn = {"id": "e" * 32, "question": "Check whether the errors are intermittent.", "finished_at": 100}
        self.prompt = PREFIX + json.dumps({
            "context": self.context, "question": self.turn["question"], "correction": True,
        })
        history = {"incidents": [{
            "source": "run-one/instance-a", "incident_id": self.record["incident_id"],
            "session_id": self.record["session_id"], "skill_sha256": self.record["skill_sha256"],
            "report_item_id": self.record["report_item_id"], "observation": self.observation,
        }]}
        metrics = {"readings": [{**self.observation, "instance": "instance-a", "status": "abnormal", "requests": 40}]}
        self.rows = [
            {"id": 2, "role": "user", "content": self.prompt},
            *self.tool_receipt(3, "incident_history", history),
            *self.tool_receipt(5, "service_metrics", metrics),
            {"id": 7, "role": "assistant", "content": "I checked the original incident and current metrics."},
        ]
        self.database = root / "chat" / self.meta["id"] / "hermes" / "state.db"
        self.database.parent.mkdir(parents=True)
        with sqlite3.connect(self.database) as db:
            db.execute("""CREATE TABLE messages(id INTEGER, session_id TEXT, role TEXT, content TEXT, tool_name TEXT,
                        tool_call_id TEXT, tool_calls TEXT)""")
            initial = {"id": 1, "role": "assistant", "content": "Initial report"}
            for row in [initial, *self.rows]:
                db.execute("INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (row["id"], self.meta["session_id"], row["role"], row.get("content"),
                            row.get("tool_name"), row.get("tool_call_id"), json.dumps(row.get("tool_calls", []))))

    def tool_receipt(self, item, name, value):
        call_id = "call-" + str(item)
        return [
            {"id": item, "role": "assistant", "tool_calls": [{"id": call_id, "function": {"name": name}}]},
            {"id": item + 1, "role": "tool", "tool_name": name, "tool_call_id": call_id,
             "content": json.dumps(value)},
        ]

    def record_turn(self, rows=None):
        return record_correction(self.run, self.scope, self.meta, self.turn, self.previous,
                                 self.rows if rows is None else rows, self.prompt)

    def test_qualified_correction_waits_for_recovery_and_retains_its_native_evidence(self):
        self.assertEqual(self.record_turn(), "recorded")
        entry = {"instance": "instance-a", "record": self.record}
        self.assertIsNone(matching_turn(self.run, entry))

        self.record["recovered_inspection_id"] = 28
        reference = matching_turn(self.run, entry)
        turn = read_turn(self.run, "instance-a", reference, self.record, self.branch)
        self.assertEqual(turn["question"], self.turn["question"])
        self.assertEqual(turn["recovered_inspection_id"], 28)
        self.assertEqual([item["item_id"] for item in turn["evidence"]], [4, 6])

        with self.assertRaisesRegex(ValueError, "no longer matches"):
            read_turn(self.run, "instance-a", reference, {**self.record, "skill_sha256": "b" * 64}, self.branch)
        with self.assertRaisesRegex(ValueError, "no longer matches"):
            read_turn(self.run, "instance-a", reference, self.record, {**self.branch, "report_item_id": 88})

    def test_wrong_environment_and_unmatched_tools_produce_no_feedback(self):
        for rows in (
            [*self.rows[:3], *self.tool_receipt(5, "service_metrics", {
                "readings": [{**self.observation, "instance": "instance-a", "environment_id": "other", "requests": 40}],
            }), self.rows[-1]],
            [*self.rows[:4], {**self.rows[4], "tool_call_id": "unrelated"}, self.rows[-1]],
        ):
            with self.subTest(rows=rows):
                self.assertEqual(self.record_turn(rows), "needs_evidence")
        self.assertFalse((self.run / "conversation-inbox").exists())

    def test_changed_native_answer_does_not_enter_learning_even_with_an_untouched_receipt(self):
        self.assertEqual(self.record_turn(), "recorded")
        self.record["recovered_inspection_id"] = 28
        with sqlite3.connect(self.database) as db:
            db.execute("UPDATE messages SET content='unrelated' WHERE id=7")
        self.assertIsNone(matching_turn(self.run, {"instance": "instance-a", "record": self.record}))

    def test_correction_refuses_a_different_incident_before_any_native_turn(self):
        context = {**self.context, "incident_id": "lab-inventory-1234567890ab"}
        with self.assertRaisesRegex(ValueError, "同一会话"):
            correction_scope(self.run, context, self.previous, self.record["skill_sha256"])
