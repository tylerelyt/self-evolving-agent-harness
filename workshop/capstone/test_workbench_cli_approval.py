"""One local recovery requires a fresh, exact, single-use authorization."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

import test_workbench
from incident_runtime import IncidentRuntime
from recovery_cli import MAX_CODE_ATTEMPTS, REQUEST_FIELDS, TTL_SECONDS, RecoveryAuthorization, call, check_url
from workbench import make_server


class AuthorizationTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.now = 1000
        self.code = None
        self.authorization = RecoveryAuthorization(Path(temporary.name), deliver=self.deliver, clock=lambda: self.now)
        self.scope = {"incident_id": "lab-payments-0123456789ab", "environment_id": "test-a", "operation": "clear-fault"}
        self.grant = self.authorization.issue(self.scope)

    def deliver(self, _challenge, scope, code, expiry):
        self.code = code
        self.delivery = {"binding": scope, "expires_at": expiry}

    def approve(self):
        return self.authorization.confirm(self.grant["challenge"], self.code)

    def use(self, *, scope=None, continuation=None):
        self.authorization.consume(self.grant["challenge"], continuation or self.grant["continuation"], scope or self.scope)

    def test_code_is_delivered_outside_the_api_and_confirmation_does_not_disclose_continuation(self):
        self.assertNotIn(self.code, json.dumps(self.grant))
        self.assertEqual(self.grant["expires_at"], self.delivery["expires_at"])
        response = self.approve()
        self.assertNotIn(self.grant["continuation"], json.dumps(response))
        self.assertEqual(response["binding"], self.delivery["binding"])
        self.assertFalse(response["identity_verified"])

    def test_unapproved_wrong_scope_and_wrong_requester_are_rejected_without_using_the_grant(self):
        with self.assertRaisesRegex(ValueError, "尚未获得人工批准"):
            self.use()
        self.approve()
        for changes in ({"scope": {**self.scope, "environment_id": "test-b"}}, {"continuation": "wrong-token"}):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "不匹配"):
                self.use(**changes)
        self.use()

    def test_confirmation_and_execution_expire(self):
        self.now += TTL_SECONDS
        with self.assertRaisesRegex(ValueError, "过期"):
            self.approve()
        self.grant = self.authorization.issue(self.scope)
        self.approve()
        self.now += TTL_SECONDS
        with self.assertRaisesRegex(ValueError, "过期"):
            self.use()

    def test_wrong_codes_are_counted_and_confirmation_cannot_be_reused(self):
        self.approve()
        with self.assertRaisesRegex(ValueError, "已批准"):
            self.approve()
        self.grant = self.authorization.issue(self.scope)
        wrong = "b" * 12 if self.code == "a" * 12 else "a" * 12
        for _ in range(MAX_CODE_ATTEMPTS):
            with self.assertRaisesRegex(ValueError, "验证码不匹配"):
                self.authorization.confirm(self.grant["challenge"], wrong)
        with self.assertRaisesRegex(ValueError, "尝试次数已用完"):
            self.approve()

    def test_concurrent_consumers_can_only_use_the_grant_once(self):
        self.approve()

        def attempt(_index):
            try:
                self.use()
            except ValueError as exc:
                return str(exc)
            return "used"

        with ThreadPoolExecutor(max_workers=6) as workers:
            results = list(workers.map(attempt, range(6)))
        self.assertEqual(results.count("used"), 1)
        self.assertEqual(sum("已消费" in result for result in results), 5)

    def test_url_is_exact_loopback(self):
        self.assertEqual(check_url("http://127.0.0.1:8765/"), "http://127.0.0.1:8765")
        for url in ("http://localhost:8765", "http://127.0.0.1@other.test:8765", "https://127.0.0.1:8765",
                    "http://127.0.0.1:8765/private", "http://other.test:8765", "http://127.0.0.1"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                check_url(url)


class WorkbenchCliTests(test_workbench.WorkbenchTestCase):
    def test_real_http_and_lab_effect_share_the_same_single_use_approval(self):
        delivered = []
        self.workbench.require_cli_approval = True
        self.workbench.recovery_cli = RecoveryAuthorization(self.workbench.root, deliver=lambda *args: delivered.append(args))
        environment = self.workbench.root / "environments/instance-a"
        environment.mkdir(parents=True)
        flag = environment / "payments.fault"
        flag.write_text("intermittent", encoding="utf-8")
        metrics = {"source": "live_lab_http_requests", "service": "payments", "environment_id": "recovery-environment",
                   "window_start": 100, "window_end": 130, "requests": 100, "error_rate": .5, "p95_ms": 20}
        evidence = {"source": "recovery-run/instance-a", "instance": "instance-a", "service": "payments",
                    "environment_id": metrics["environment_id"], "incident_id": "lab-payments-0123456789ab",
                    "scope": "instance-a/recovery-environment/payments", "report": {"analysis": "verified report"},
                    "session_id": "investigation-session", "report_item_id": 20, "skill_sha256": "a" * 64,
                    "observation": metrics, "evidence": "runs/recovery-run/investigation.json",
                    "report_sha256": "b" * 64, "page_sha256": "c" * 64}
        server = make_server(self.workbench, "127.0.0.1", 0, Path(__file__).parent / "web/index.html")
        self.addCleanup(server.server_close)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.shutdown)
        origin = f"http://127.0.0.1:{server.server_port}"
        with patch.object(self.workbench, "recovery_evidence", return_value=evidence), patch("fleet.get_snapshot", return_value=metrics):
            ticket = call(origin, "recovery_cli_request", source=evidence["source"], incident_id=evidence["incident_id"])
            operation = {field: ticket["binding"][field] for field in REQUEST_FIELDS}
            execute = {"challenge": ticket["challenge"], "continuation": ticket["continuation"], **operation}
            self.assertTrue(flag.exists())
            with self.assertRaisesRegex(ValueError, "逐笔授权"):
                call(origin, "recovery_approve", confirmed=True, **operation)
            with self.assertRaisesRegex(ValueError, "尚未获得人工批准"):
                call(origin, "recovery_cli_execute", **execute)
            call(origin, "recovery_cli_confirm", challenge=ticket["challenge"], code=delivered[0][2])
            self.assertTrue(flag.exists())
            receipt = call(origin, "recovery_cli_execute", **execute)
            self.assertFalse(flag.exists())
            self.assertEqual(receipt["execution"]["operation"], operation["operation"])
            self.assertEqual(receipt["approval"]["source"], "local_cli_approval")
            self.assertEqual(receipt["approval"]["request_context"]["challenge"], ticket["challenge"])
            with self.assertRaisesRegex(ValueError, "已消费"):
                call(origin, "recovery_cli_execute", **execute)
        ledger = IncidentRuntime(self.workbench.root / "recovery/incidents.sqlite3").report()
        self.assertEqual(sum(row["kind"] == "action_executed" for row in ledger["events"]), 1)


if __name__ == "__main__":
    unittest.main()
