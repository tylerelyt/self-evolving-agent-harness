"""Ownership, uncertain dispatches and exact approval binding for local recovery."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from incident_runtime import IncidentRuntime
from recovery_resume import LeaseLost, RecoveryStore, _binding, execute_recovery, recovery_progress


class RecoveryResumeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.environment = self.root / "environments/instance-a"
        self.environment.mkdir(parents=True)
        self.flag = self.environment / "payments.fault"
        self.flag.touch()
        marker = self.flag.stat()
        incident = "lab-payments-0123456789ab"
        self.request = {"incident_id": incident, "operation": incident + "-clear-fault", "action": "clear_lab_fault",
                        "source": "existing-run/instance-a", "scope": "instance-a/example-environment/payments",
                        "instance": "instance-a", "environment_id": "example-environment", "service": "payments",
                        "session_id": "existing-session", "report_item_id": 20, "skill_sha256": "a" * 64,
                        "report_sha256": "b" * 64, "page_sha256": "c" * 64,
                        "fault_generation": {"inode": marker.st_ino, "mtime_ns": marker.st_mtime_ns}}
        self.approval = {**{key: self.request[key] for key in ("incident_id", "operation", "scope")},
                         "actor": "local-workbench-user", "confirmed": True}
        directory = self.root / "recovery"
        directory.mkdir()
        runtime = IncidentRuntime(directory / "incidents.sqlite3")
        runtime.observe(incident + "-trigger", incident, self.request["scope"], 50, 50)
        runtime.start(incident, self.request["skill_sha256"])
        runtime.request_action(incident, self.request["operation"], "investigation.json", action=self.request["action"])
        runtime.approve(incident, self.request["operation"], self.request["scope"], self.approval["actor"])
        self.runtime = runtime
        self.store = RecoveryStore(directory / "continuations.sqlite3")

    def test_busy_lease_and_stale_owner_cannot_advance(self):
        binding, actor = _binding(self.request), self.approval["actor"]
        first = self.store.claim(binding, actor, seconds=20, allow_dispatch=True)
        with self.assertRaisesRegex(RuntimeError, "仍持有"):
            self.store.claim(binding, actor, seconds=20, allow_dispatch=True)
        self.store.release(first)
        second = self.store.claim(binding, actor, seconds=20, allow_dispatch=True)
        self.assertEqual((first.epoch, second.epoch), (1, 2))
        with self.assertRaises(LeaseLost):
            self.store.begin(first)
        self.assertFalse(recovery_progress(self.root, self.request)["intent"])

    def test_submit_without_tool_receipt_never_retries_even_if_fault_still_appears(self):
        first = self.store.claim(_binding(self.request), self.approval["actor"], seconds=20, allow_dispatch=True)
        self.store.begin(first)
        self.store.release(first)
        with patch("fleet.clear_lab_fault") as effect:
            result = execute_recovery(self.root, self.request, self.approval, allow_dispatch=False)
            effect.assert_not_called()
        self.assertEqual((result["status"], result["owner_epoch"], result["receipt"]), ("pending_reconciliation", 2, None))
        self.assertEqual(result["events"][-1]["kind"], "tool_receipt_missing")
        self.assertTrue(self.flag.is_file())
        self.assertEqual(self.runtime.report()["incidents"][0]["state"], "APPROVED")

    def test_replay_rejects_different_session_or_skill_version(self):
        first = self.store.claim(_binding(self.request), self.approval["actor"], seconds=20, allow_dispatch=True)
        self.store.begin(first)
        self.store.release(first)
        for changes in ({"session_id": "other"}, {"report_item_id": 21}, {"skill_sha256": "0" * 64}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                execute_recovery(self.root, {**self.request, **changes}, self.approval, allow_dispatch=False)
        self.assertTrue(self.flag.is_file())

    def test_resume_entry_will_not_dispatch_first_attempt(self):
        with self.assertRaisesRegex(ValueError, "不能首次派发"):
            execute_recovery(self.root, self.request, self.approval, allow_dispatch=False)
        self.assertIsNone(recovery_progress(self.root, self.request))
        self.assertTrue(self.flag.is_file())


if __name__ == "__main__":
    unittest.main()
