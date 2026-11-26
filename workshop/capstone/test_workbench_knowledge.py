"""Offline evidence and failure checks for scoped workbench knowledge retrieval."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent / "patrol"))
import workbench_chat as chat
import workbench_knowledge as knowledge


class _KnowledgeFixture(unittest.TestCase):
    """Use isolated files and an in-memory remote, never an OpenViking server."""

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.environments = {"instance-a": "a" * 32, "instance-b": "b" * 32}
        for instance, identifier in self.environments.items():
            self.set_scope(instance, identifier)
        env = patch.dict(os.environ, {
            "ONCALL_WORKBENCH_OPENVIKING": "1",
            "OPENVIKING_ENDPOINT": "http://127.0.0.1:20423",
            "OPENVIKING_ACCOUNT": "test",
            "OPENVIKING_USER": "test",
            "OPENVIKING_API_KEY": "",
        })
        env.start()
        self.addCleanup(env.stop)
        metrics = patch.object(knowledge, "get_snapshot", side_effect=self.get_snapshot)
        metrics.start()
        self.addCleanup(metrics.stop)
        self.index = {}
        self.writes = []
        self.reads = []
        self.reader_calls = []
        self.available = True
        self.visible = True
        self.resolved_uri = None
        remote = patch.multiple(knowledge, publish=self.publish,
                                read_only_manager=self.reader, search_read=self.targeted,
                                native_call=self.native)
        remote.start()
        self.addCleanup(remote.stop)

    def set_scope(self, instance, environment_id):
        self.environments[instance] = environment_id
        scope = self.root / "environments" / instance / "environment-scope.json"
        scope.parent.mkdir(parents=True, exist_ok=True)
        scope.write_text(json.dumps({"environment_id": environment_id}))

    def get_snapshot(self, state, service):
        return {"environment_id": self.environments[state.name]}

    def publish(self, namespace, uri, content, instance):
        if not self.available:
            raise OSError("private endpoint details")
        self.assertTrue(uri.startswith("viking://resources/" + namespace + "/"))
        self.writes.append(uri)
        self.index[uri] = content
        return {"uri": uri, "sha256": knowledge.digest(content), "publisher": instance}

    @contextmanager
    def reader(self, instance, session_id):
        self.reader_calls.append((instance, session_id))
        if not self.available:
            raise OSError("private endpoint details")
        yield object()

    def targeted(self, reader, parent, query, uri):
        self.reads.append(uri)
        self.assertTrue(uri.startswith(parent + "/"))
        return self.index.get(uri) if self.visible else None

    def native(self, reader, name, args):
        if name == "viking_search":
            # Deliberately return other scopes too: the consumer must only
            # accept known publications in its Harness-assigned scope.
            return {"results": [{"type": "resource", "uri": uri}
                                for uri in self.index] if self.visible else []}
        self.assertEqual(name, "viking_read")
        uri = args["uri"]
        self.reads.append(uri)
        return {"uri": uri, "resolved_uri": self.resolved_uri or uri,
                "level": "full", "content": self.index[uri]}

    def publish_manual(self, body="Verify current HTTP metrics and the matching incident.",
                       *, instance="instance-a", service="orders"):
        return knowledge.publish_manual(self.root, instance, service, "Orders handbook",
                                        body, "services/oncall.md")

    def recall(self, facts=None, query=None, *, instance="instance-a", service="orders"):
        return knowledge.lookup(self.root, instance, service, facts or [], query)

    def fact(self, **changes):
        return {
            "incident_id": "lab-orders-" + "d" * 12, "instance": "instance-a",
            "service": "orders", "environment_id": self.environments["instance-a"],
            "source_session_id": "patrol-orders-" + "a" * 32, "source_report_item_id": 11,
            "investigation_session_id": "patrol-fork-" + "b" * 32, "investigation_report_item_id": 19,
            "probe_statuses": [503, 200, 503], "recovery_end": 123,
            "source_skill_sha256": "a" * 64, **changes,
        }

    def assert_unavailable(self, result):
        self.assertFalse(result["success"], result)
        self.assertEqual(result["facts"], [])
        self.assertEqual(result["manuals"], [])
        self.assertTrue(result.get("error"), result)
        self.assertNotIn("private endpoint", result["error"])


class KnowledgeTests(_KnowledgeFixture):
    def test_default_disabled_never_reads_configuration_or_calls_a_remote(self):
        with patch.dict(os.environ):
            os.environ.pop("ONCALL_WORKBENCH_OPENVIKING", None)
            with (patch.object(knowledge, "settings", side_effect=AssertionError("configuration read")),
                  patch.object(knowledge, "publish", side_effect=AssertionError("remote write")),
                  patch.object(knowledge, "read_only_manager", side_effect=AssertionError("remote read"))):
                self.assertFalse(knowledge.enabled())
                self.assertEqual(knowledge.snapshot(self.root), {"enabled": False, "manuals": []})
                self.assert_unavailable(self.recall([self.fact()]))
                with self.assertRaises(ValueError):
                    self.publish_manual()
        self.assertEqual(self.writes, [])
        self.assertEqual(self.reader_calls, [])
        self.assertFalse((self.root / "knowledge").exists())

    def test_enablement_requires_the_explicit_flag(self):
        for value in ("0", "", "true", "yes"):
            with self.subTest(value=value), patch.dict(os.environ, {"ONCALL_WORKBENCH_OPENVIKING": value}):
                self.assertFalse(knowledge.enabled())

    def test_same_scope_joins_remote_handbook_with_verified_fact_and_sources(self):
        manual = self.publish_manual()
        result = self.recall({"facts": [self.fact()]}, "orders")
        self.assertTrue(result["success"], result)
        self.assertTrue(result["historical_only"])
        self.assertEqual(result["scope"], {"instance": "instance-a", "service": "orders",
                                          "environment_id": self.environments["instance-a"]})
        self.assertEqual(len(result["manuals"]), 1)
        self.assertEqual(result["manuals"][0]["uri"], manual["uri"])
        self.assertEqual(result["manuals"][0]["sources"][0]["reference"], "services/oncall.md")
        self.assertIn("Verify current HTTP metrics", result["manuals"][0]["content"])
        self.assertEqual(len(result["facts"]), 1)
        fact = result["facts"][0]
        self.assertEqual([source["item_id"] for source in fact["sources"]], [11, 19])
        self.assertIn(fact["uri"], self.reads)
        before = len(self.reads)
        self.recall([self.fact()], "orders")
        self.assertIn(fact["uri"], self.reads[before:])
        self.assertEqual(self.writes.count(fact["uri"]), 1)

    def test_service_and_instance_scopes_do_not_accept_remote_cross_hits(self):
        expected = self.publish_manual()
        other_instance = self.publish_manual(instance="instance-b")
        other_service = self.publish_manual(service="payments")
        bad_facts = [self.fact(instance="instance-b"), self.fact(environment_id="c" * 32),
                     self.fact(service="payments", incident_id="lab-payments-" + "e" * 12,
                               source_session_id="patrol-payments-" + "c" * 32)]
        before_writes, before_reads = len(self.writes), len(self.reads)
        result = self.recall(bad_facts, "orders")
        self.assertTrue(result["success"], result)
        self.assertEqual(result["facts"], [])
        self.assertEqual([item["uri"] for item in result["manuals"]], [expected["uri"]])
        self.assertEqual(len(self.writes), before_writes)
        self.assertNotIn(other_instance["uri"], self.reads[before_reads:])
        self.assertNotIn(other_service["uri"], self.reads[before_reads:])

    def test_namespace_changes_with_environment_service_instance_and_server_identity(self):
        env = self.environments["instance-a"]
        base = knowledge.namespace_for(self.root, "instance-a", "orders", env)
        self.assertEqual(base, knowledge.namespace_for(self.root, "instance-a", "orders", env))
        for instance, service, environment in (("instance-b", "orders", env),
                                               ("instance-a", "payments", env),
                                               ("instance-a", "orders", "c" * 32)):
            with self.subTest(scope=(instance, service, environment)):
                self.assertNotEqual(base, knowledge.namespace_for(self.root, instance, service, environment))
        with patch.dict(os.environ, {"OPENVIKING_USER": "another-user"}):
            self.assertNotEqual(base, knowledge.namespace_for(self.root, "instance-a", "orders", env))

    def test_changed_environment_excludes_old_manual_and_fact(self):
        old_manual = self.publish_manual()
        old_fact = self.fact()
        self.assertEqual(len(self.recall([old_fact])["facts"]), 1)
        self.set_scope("instance-a", "c" * 32)
        before_writes, before_reads = len(self.writes), len(self.reads)
        result = self.recall([old_fact], "orders")
        self.assertTrue(result["success"], result)
        self.assertEqual(result["scope"]["environment_id"], "c" * 32)
        self.assertEqual(result["manuals"], [])
        self.assertEqual(result["facts"], [])
        self.assertEqual(len(self.writes), before_writes)
        self.assertNotIn(old_manual["uri"], self.reads[before_reads:])
        self.assertEqual(knowledge.snapshot(self.root)["manuals"], [])

    def test_current_http_environment_must_match_the_bound_environment(self):
        with patch.object(knowledge, "get_snapshot", return_value={"environment_id": "f" * 32}):
            with self.assertRaises(ValueError):
                knowledge.current_environment(self.root, "instance-a", "orders", live=True)
            self.assert_unavailable(self.recall([self.fact()]))
            with self.assertRaises(ValueError):
                self.publish_manual()
        self.assertEqual(self.writes, [])
        self.assertEqual(self.reader_calls, [])

    def test_unknown_scope_fails_before_a_remote_call(self):
        for instance, service in ((None, "orders"), ("instance-a", None),
                                  ("instance-c", "orders"), ("instance-a", "not-a-service")):
            with self.subTest(scope=(instance, service)):
                self.assert_unavailable(self.recall(instance=instance, service=service))
        self.assertEqual(self.writes, [])
        self.assertEqual(self.reader_calls, [])

    def test_identical_publication_does_not_create_another_revision(self):
        initial = self.publish_manual()
        repeated = self.publish_manual()
        self.assertEqual(initial, repeated)
        self.assertEqual(len(list((self.root / "knowledge/manual-revisions").glob("*.json"))), 1)
        updated = self.publish_manual("Verify the current dependency metrics before judging health.")
        self.assertEqual(updated["manual_id"], initial["manual_id"])
        self.assertNotEqual(updated["revision_id"], initial["revision_id"])
        self.assertEqual(updated["previous_revision_id"], initial["revision_id"])
        self.assertEqual([item["uri"] for item in knowledge.snapshot(self.root)["manuals"]], [updated["uri"]])
        self.assertEqual(len(list((self.root / "knowledge/manual-revisions").glob("*.json"))), 2)
        self.assertEqual([item["uri"] for item in self.recall(query="orders")["manuals"]], [updated["uri"]])

    def test_failed_publication_is_not_advertised_and_can_be_retried(self):
        self.visible = False
        with self.assertRaisesRegex(RuntimeError, "Retry publication"):
            self.publish_manual()
        self.assertEqual(knowledge.snapshot(self.root)["manuals"], [])
        self.visible = True
        published = self.publish_manual()
        self.assertEqual([item["uri"] for item in knowledge.snapshot(self.root)["manuals"]], [published["uri"]])

    def test_unindexed_fact_is_pending_then_retried_without_claiming_a_match(self):
        self.visible = False
        first = self.recall([self.fact()])
        self.assertTrue(first["success"], first)
        self.assertEqual(first["pending_facts"], 1)
        self.assertEqual(first["facts"], [])
        self.visible = True
        second = self.recall([self.fact()])
        self.assertTrue(second["success"], second)
        self.assertEqual(len(second["facts"]), 1)
        self.assertEqual(self.writes.count(second["facts"][0]["uri"]), 2)

    def test_outage_is_an_error_even_with_local_published_records(self):
        self.publish_manual()
        warm = self.recall([self.fact()])
        self.assertEqual(len(warm["facts"]), 1)
        self.available = False
        for query in (None, "orders"):
            with self.subTest(query=query):
                self.assert_unavailable(self.recall([self.fact()], query))

    def test_wrong_remote_manual_or_fact_bytes_reject_the_entire_result(self):
        manual = self.publish_manual()
        fact = self.recall([self.fact()])["facts"][0]
        for uri in (manual["uri"], fact["uri"]):
            with self.subTest(uri=uri):
                original = self.index[uri]
                self.index[uri] = "different remote resource bytes"
                try:
                    self.assert_unavailable(self.recall([self.fact()], "orders"))
                finally:
                    self.index[uri] = original

    def test_remote_read_must_resolve_to_the_requested_resource(self):
        self.publish_manual()
        self.resolved_uri = "viking://resources/another-scope/manual.md"
        self.assert_unavailable(self.recall(query="orders"))

    def test_administration_snapshot_does_not_imply_a_remote_read(self):
        manual = self.publish_manual()
        before = len(self.reader_calls), len(self.reads)
        result = knowledge.snapshot(self.root)
        self.assertEqual([item["uri"] for item in result["manuals"]], [manual["uri"]])
        self.assertEqual((len(self.reader_calls), len(self.reads)), before)

    def test_oversized_input_is_rejected_before_publication(self):
        with self.assertRaises(ValueError):
            self.publish_manual("x" * (knowledge.MANUAL_LIMIT + 1))
        self.assertEqual(self.writes, [])


class CombinedLookupTests(_KnowledgeFixture):
    def test_joint_read_keeps_local_facts_separate_and_never_publishes_them(self):
        manual = self.publish_manual()
        fact = self.fact()
        before_writes = list(self.writes)
        with patch.object(knowledge, "lookup", wraps=knowledge.lookup) as remote_lookup:
            result = knowledge.combined_lookup(self.root, "instance-a", "orders",
                                               {"facts": [fact]}, "orders")
        remote_lookup.assert_called_once_with(self.root, "instance-a", "orders", [], "orders")
        self.assertEqual(self.writes, before_writes)
        self.assertTrue(result["success"], result)
        self.assertEqual(result["backend"], "local_memory_and_openviking")
        self.assertTrue(result["historical_only"])
        self.assertTrue(result["current_state_requires_fresh_metrics"])
        self.assertEqual(result["facts"], [{**fact, "publication_status": "published"}])
        self.assertEqual([item["uri"] for item in result["manuals"]], [manual["uri"]])
        local, team = result["local_memory"], result["team_knowledge"]
        self.assertEqual(local["backend"], "sqlite_published_facts")
        self.assertTrue(local["success"])
        self.assertTrue(local["published_only"])
        self.assertEqual(local["facts"], result["facts"])
        self.assertEqual(team["backend"], "openviking")
        self.assertTrue(team["success"])
        self.assertEqual(team["facts"], [])
        self.assertEqual(team["manuals"], result["manuals"])
        self.assertFalse((self.root / "knowledge/fact-publications").exists())

    def test_combined_read_excludes_foreign_local_facts(self):
        expected = self.fact()
        foreign = [self.fact(instance="instance-b"), self.fact(environment_id="c" * 32),
                   self.fact(service="payments", incident_id="lab-payments-" + "e" * 12,
                             source_session_id="patrol-payments-" + "c" * 32),
                   {"incident_id": "missing provenance"}, "not a record"]
        result = knowledge.combined_lookup(self.root, "instance-a", "orders", foreign + [expected])
        self.assertTrue(result["success"], result)
        self.assertEqual(result["facts"], [{**expected, "publication_status": "published"}])
        self.assertEqual(self.writes, [])

    def test_new_environment_excludes_old_local_facts_and_remote_manuals(self):
        self.publish_manual()
        old_fact = self.fact()
        self.set_scope("instance-a", "c" * 32)
        before_writes = list(self.writes)
        result = knowledge.combined_lookup(self.root, "instance-a", "orders", [old_fact], "orders")
        self.assertTrue(result["success"], result)
        self.assertEqual(result["scope"]["environment_id"], "c" * 32)
        self.assertEqual(result["facts"], [])
        self.assertEqual(result["manuals"], [])
        self.assertEqual(self.writes, before_writes)

    def test_environment_rebuilt_during_remote_read_discards_both_sources(self):
        manual = self.publish_manual()
        old_fact = self.fact()
        remote_lookup = knowledge.lookup
        before_writes = list(self.writes)
        completed_remote = []

        def rebuild_after_read(*args, **kwargs):
            receipt = remote_lookup(*args, **kwargs)
            self.assertTrue(receipt["success"], receipt)
            self.assertEqual([item["uri"] for item in receipt["manuals"]], [manual["uri"]])
            completed_remote.append(receipt)
            self.set_scope("instance-a", "c" * 32)
            return receipt

        with patch.object(knowledge, "lookup", side_effect=rebuild_after_read):
            result = knowledge.combined_lookup(self.root, "instance-a", "orders", [old_fact], "orders")

        self.assertEqual(len(completed_remote), 1)
        self.assertIn(manual["uri"], self.reads)
        self.assert_unavailable(result)
        self.assertIn("environment changed", result["error"])
        self.assertEqual(self.writes, before_writes)
        self.assertNotIn("local_memory", result)
        self.assertNotIn("team_knowledge", result)

    def test_team_outage_preserves_local_fact_without_claiming_remote_success(self):
        self.publish_manual()
        fact = self.fact()
        self.available = False
        before_writes = list(self.writes)
        result = knowledge.combined_lookup(self.root, "instance-a", "orders", [fact], "orders")
        self.assertFalse(result["success"], result)
        self.assertEqual(result["manuals"], [])
        self.assertEqual(result["facts"], [{**fact, "publication_status": "published"}])
        self.assertTrue(result["local_memory"]["success"])
        self.assertEqual(result["local_memory"]["facts"], result["facts"])
        self.assert_unavailable(result["team_knowledge"])
        self.assertEqual(self.writes, before_writes)

    def test_corrupted_remote_manual_cannot_hide_as_successful_local_recall(self):
        manual = self.publish_manual()
        fact = self.fact()
        self.index[manual["uri"]] = "altered handbook"
        result = knowledge.combined_lookup(self.root, "instance-a", "orders", [fact], "orders")
        self.assertFalse(result["success"], result)
        self.assertEqual(result["manuals"], [])
        self.assertEqual(result["facts"], [{**fact, "publication_status": "published"}])
        self.assertTrue(result["local_memory"]["success"])
        self.assert_unavailable(result["team_knowledge"])


class ConversationKnowledgeTests(_KnowledgeFixture):
    """Check the existing conversation tool contract without starting an Agent."""

    def test_default_tool_retains_local_memory_without_enabling_openviking(self):
        local = {"historical_only": True, "facts": [self.fact()], "published_only": True}
        with patch.dict(os.environ):
            os.environ.pop("ONCALL_WORKBENCH_OPENVIKING", None)
            with (patch.object(chat, "memories", return_value=local) as memories,
                  patch.object(knowledge, "combined_lookup", side_effect=AssertionError("new lookup"))):
                for stage in (3, 4):
                    tools = chat.simple_tools(self.root, {"instance": "instance-a", "service": "orders"}, stage)
                    self.assertEqual(tools["memory_lookup"]["handler"](), local)
                self.assertEqual(memories.call_count, 2)
        self.assertEqual(self.reader_calls, [])

    def test_enabled_conversation_tool_joins_fact_and_manual_in_the_same_receipt(self):
        manual = self.publish_manual()
        local = {"historical_only": True, "facts": [self.fact()], "published_only": True}
        context = {"instance": "instance-a", "service": "orders"}
        before_writes = list(self.writes)
        with patch.object(chat, "memories", return_value=local) as memories:
            for stage in (3, 4):
                tools = chat.simple_tools(self.root, context, stage)
                result = tools["memory_lookup"]["handler"](query="orders")
                self.assertTrue(result["success"], result)
                self.assertEqual(result["backend"], "local_memory_and_openviking")
                self.assertTrue(result["historical_only"])
                self.assertEqual([item["uri"] for item in result["manuals"]], [manual["uri"]])
                self.assertEqual([item["incident_id"] for item in result["facts"]], [self.fact()["incident_id"]])
                self.assertEqual(result["facts"][0]["source_report_item_id"], 11)
                self.assertEqual(result["team_knowledge"]["facts"], [])
                self.assertTrue(result["local_memory"]["published_only"])
            self.assertEqual(memories.call_count, 2)
            self.assertEqual(memories.call_args.args, (self.root, context))
        self.assertEqual(self.writes, before_writes)

    def test_early_stage_does_not_expose_or_call_knowledge(self):
        with (patch.object(chat, "memories", side_effect=AssertionError("premature history read")),
              patch.object(knowledge, "combined_lookup", side_effect=AssertionError("premature knowledge read"))):
            for stage in (0, 1, 2):
                tools = chat.simple_tools(self.root, {"instance": "instance-a", "service": "orders"}, stage)
                self.assertNotIn("memory_lookup", tools)
        self.assertEqual(self.reader_calls, [])

    def test_enabled_tool_requires_one_selected_service_and_environment(self):
        with patch.object(chat, "memories", side_effect=AssertionError("unscoped history read")):
            for context in ({}, {"instance": "instance-a"}, {"service": "orders"}):
                with self.subTest(context=context):
                    tools = chat.simple_tools(self.root, context, 3)
                    self.assert_unavailable(tools["memory_lookup"]["handler"]())
        self.assertEqual(self.reader_calls, [])


if __name__ == "__main__":
    unittest.main()
