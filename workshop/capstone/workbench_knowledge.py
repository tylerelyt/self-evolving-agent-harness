"""Publish operator handbooks and recall scoped evidence through real OpenViking."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
from threading import RLock
import time
from uuid import uuid4

# Workbench entry points already expose the pinned patrol modules.
from environment import SERVICES, get_snapshot, load_json, write_json
from openviking_handoff import (
    PEERS, digest, fact_body, fact_uri, namespace_uri, native_call, publish,
    read_only_manager, search_read, settings,
)
from shared_facts import FACT_FIELDS, validate_fact

NATIVE_READ_LOCK = RLock()
MANUAL_LIMIT = 32 * 1024


def enabled():
    return os.environ.get("ONCALL_WORKBENCH_OPENVIKING") == "1"


def current_environment(root, instance, service, *, live=False):
    if instance not in PEERS or service not in SERVICES:
        raise ValueError("Choose an assigned instance and service")
    state = root / "environments" / instance
    environment_id = load_json(state / "environment-scope.json")["environment_id"]
    if not isinstance(environment_id, str) or not re.fullmatch(r"[0-9a-f]{32}", environment_id):
        raise ValueError("The workbench environment identity is invalid")
    if live and get_snapshot(state, service)["environment_id"] != environment_id:
        raise ValueError("The service no longer belongs to this workbench environment")
    return environment_id


def namespace_for(root, instance, service, environment_id):
    config = settings()
    identity = json.dumps([str(root.resolve()), config["endpoint"], config["account"], config["user"],
                           instance, service, environment_id], separators=(",", ":"))
    return "capstone-" + digest(identity)[:32]


def registry(directory):
    try:
        return load_json(directory / "manuals.json")
    except FileNotFoundError:
        return {}


@contextmanager
def authority(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / ".publish.lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def public_manual(record):
    return {key: value for key, value in record.items() if key not in {"body", "query", "namespace"}}


def snapshot(root):
    """List verified publication receipts. This endpoint does not perform a retrieval."""
    result = {"enabled": enabled(), "manuals": []}
    if not result["enabled"]:
        return result
    root = Path(root)
    try:
        settings()
        values = registry(root / "knowledge")
    except (OSError, ValueError, TypeError):
        return {**result, "error": "Configure a valid loopback OpenViking endpoint"}
    for record in values.values():
        try:
            current = current_environment(root, record["instance"], record["service"])
        except (OSError, ValueError, KeyError):
            continue
        namespace = namespace_for(root, record["instance"], record["service"], current)
        if record["namespace"] == namespace:
            result["manuals"].append(public_manual(record))
    result["manuals"].sort(key=lambda entry: entry["published_at"], reverse=True)
    return result


def bounded_text(value, label, max_bytes, *, multiline=False):
    if not isinstance(value, str):
        raise ValueError(f"{label} must be text")
    text = value if multiline else value.strip()
    if (not text.strip() or len(text.encode("utf-8")) > max_bytes
            or any(ord(char) < 32 and (not multiline or char not in "\r\n\t") for char in text)):
        raise ValueError(f"{label} is empty, too long, or contains control characters")
    return text


def publish_manual(root, instance, service, title, content, source):
    if not enabled():
        raise ValueError("OpenViking is not enabled for this workbench")
    title = bounded_text(title, "Handbook title", 300)
    content = bounded_text(content, "Handbook content", MANUAL_LIMIT, multiline=True)
    source = bounded_text(source, "Handbook source", 1000)
    root = Path(root)
    directory = root / "knowledge"
    environment_id = current_environment(root, instance, service, live=True)
    namespace = namespace_for(root, instance, service, environment_id)
    manual_id = digest(namespace + "\n" + title.casefold())[:32]
    # The native Hermes full-read tool strips surrounding whitespace.
    body = f"# {title}\n\n{content}\n\n来源：{source}"
    revision = digest(body)
    uri = f"{namespace_uri(namespace)}/manual-{manual_id}-{revision}.md"
    with authority(directory):
        entries = registry(directory)
        prior = entries.get(manual_id)
        try:
            receipt = publish(namespace, uri, body, instance)
            with NATIVE_READ_LOCK, read_only_manager(instance, f"workbench-{uuid4().hex}") as reader:
                confirmed = search_read(reader, namespace_uri(namespace), title, uri)
            if (receipt["uri"], receipt["sha256"], confirmed) != (uri, revision, body):
                raise RuntimeError("The handbook revision is not visible in native OpenViking")
        except Exception:
            raise RuntimeError("OpenViking could not publish and verify this handbook. Retry publication.") from None
        if prior is not None and prior["revision_id"] == revision:
            return public_manual(prior)
        record = {
            "manual_id": manual_id, "revision_id": revision, "sha256": revision, "namespace": namespace,
            "instance": instance, "environment_id": environment_id, "service": service,
            "title": title, "source": source, "sources": [{"kind": "operator-manual", "reference": source}],
            "body": body, "query": title, "uri": uri, "published_at": time.time(),
            "publication_status": "published",
            "previous_revision_id": prior["revision_id"] if prior else None,
        }
        archive = directory / "manual-revisions" / f"{manual_id}-{revision}.json"
        archive.parent.mkdir(mode=0o700, exist_ok=True)
        if not archive.is_file():
            write_json(archive, record)
        entries[manual_id] = record
        write_json(directory / "manuals.json", entries)
    return public_manual(record)


def fact_candidates(namespace, instance, service, environment_id, facts):
    if isinstance(facts, dict):
        facts = facts.get("facts", [])
    candidates = {}
    if not isinstance(facts, list):
        raise ValueError("Expected verified incident facts")
    for entry in facts[-12:]:
        try:
            fact = {key: entry[key] for key in FACT_FIELDS}
            validate_fact(fact)
        except (KeyError, TypeError, ValueError):
            continue
        if (fact["instance"], fact["service"], fact["environment_id"]) != (instance, service, environment_id):
            continue
        uri = fact_uri(namespace, fact["incident_id"], environment_id)
        body = fact_body(fact)
        proof = {
            **fact, "uri": uri, "sha256": digest(body),
            "sources": [
                {"kind": "incident-report", "session_id": fact["source_session_id"],
                 "item_id": fact["source_report_item_id"]},
                {"kind": "investigation-report", "session_id": fact["investigation_session_id"],
                 "item_id": fact["investigation_report_item_id"]},
            ],
        }
        candidates[uri] = ("facts", body, fact["incident_id"], proof)
    return candidates


def index_fact(namespace, instance, uri, body, expected, directory):
    # Files only attest previous publication to this server. Actual retrieval always goes to OpenViking.
    marker = directory / f"{digest(uri)}-{expected}"
    if marker.is_file():
        return None
    receipt = publish(namespace, uri, body, instance)
    if (receipt["uri"], receipt["sha256"]) != (uri, expected):
        raise RuntimeError("Unexpected OpenViking fact publication receipt")
    return marker


def search_known(reader, remote_root, query, candidates):
    hits = native_call(reader, "viking_search", {
        "query": query, "mode": "fast", "scope": remote_root, "limit": 12,
    })["results"]
    for uri in dict.fromkeys(hit.get("uri") for hit in hits if hit.get("type") == "resource"):
        if uri not in candidates:
            continue
        receipt = native_call(reader, "viking_read", {"uri": uri, "level": "full"})
        if (receipt["uri"], receipt["resolved_uri"], receipt["level"]) != (uri, uri, "full"):
            raise ValueError("OpenViking returned a different resource")
        yield uri, receipt["content"]


def lookup(root, instance, service, facts, query=None):
    """Read current, scoped references and cite their original evidence."""
    result = {"backend": "openviking", "historical_only": True, "success": False,
              "facts": [], "manuals": [], "read_at": time.time()}
    if not enabled():
        return {**result, "error": "OpenViking is disabled"}
    if query is not None:
        query = bounded_text(query, "Search query", 1000, multiline=True)
    root = Path(root)
    directory = root / "knowledge"
    try:
        environment_id = current_environment(root, instance, service, live=True)
        namespace = namespace_for(root, instance, service, environment_id)
        remote_root = namespace_uri(namespace)
        scope = {"instance": instance, "service": service, "environment_id": environment_id}
        result["scope"] = scope
        manuals = {
            entry["uri"]: ("manuals", entry["body"], entry["query"], public_manual(entry))
            for entry in registry(directory).values() if entry["namespace"] == namespace
        }
        history = fact_candidates(namespace, instance, service, environment_id, facts)
        pending = {
            uri: index_fact(namespace, instance, uri, body, proof["sha256"], directory / "fact-publications")
            for uri, (_, body, _, proof) in history.items()
        }
        with NATIVE_READ_LOCK, read_only_manager(instance, f"workbench-{uuid4().hex}") as reader:
            pending_count = 0
            for uri, marker in pending.items():
                if marker is None:
                    continue
                _, expected, term, _ = history[uri]
                actual = search_read(reader, remote_root, term, uri)
                if actual is None:
                    pending_count += 1
                    del history[uri]
                    continue
                if actual != expected:
                    raise ValueError("OpenViking returned nonmatching fact bytes")
                marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                marker.touch(exist_ok=True, mode=0o600)
            if pending_count:
                result["pending_facts"] = pending_count
            candidates = {**manuals, **history}
            if query:
                reads = search_known(reader, remote_root, query, candidates)
            else:
                reads = (
                    (uri, search_read(reader, remote_root, term, uri))
                    for uri, (_, _, term, _) in list(manuals.items())[-6:] + list(history.items())[-6:]
                )
            for uri, actual in reads:
                if actual is None:
                    continue
                kind, expected, _, metadata = candidates[uri]
                if actual != expected or digest(actual) != metadata["sha256"]:
                    raise ValueError("OpenViking returned nonmatching resource bytes")
                if kind == "manuals":
                    metadata = {**metadata, "content": actual}
                result[kind].append(metadata)
        current_uris = {entry["uri"] for entry in registry(directory).values()
                        if entry["namespace"] == namespace}
        result["manuals"] = [entry for entry in result["manuals"] if entry["uri"] in current_uris]
    except Exception:
        return {**result, "facts": [], "manuals": [], "error": "OpenViking knowledge unavailable"}
    return {**result, "success": True}


def combined_lookup(root, instance, service, facts, query=None):
    """Keep published local facts and remotely read handbooks distinct in one receipt.

    This tool does not publish local facts. A provider failure cannot turn a
    known local fact into a remote hit, or turn an unavailable library into an
    empty successful search.
    """
    result = {
        "backend": "local_memory_and_openviking", "historical_only": True,
        "success": False, "facts": [], "manuals": [], "read_at": time.time(),
        "current_state_requires_fresh_metrics": True,
    }
    try:
        environment_id = current_environment(Path(root), instance, service, live=True)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        return {**result, "error": "Select an available environment and service before retrieving knowledge"}
    result["scope"] = {"instance": instance, "service": service, "environment_id": environment_id}
    rows = facts.get("facts", []) if isinstance(facts, dict) else facts
    if not isinstance(rows, list):
        raise ValueError("Expected published local incident facts")
    scoped = []
    for row in rows[-12:]:
        if not isinstance(row, dict):
            continue
        try:
            candidate = {key: row[key] for key in FACT_FIELDS}
            validate_fact(candidate)
        except (KeyError, TypeError, ValueError):
            continue
        if (candidate["instance"], candidate["service"], candidate["environment_id"]) == (instance, service, environment_id):
            scoped.append({**candidate, "publication_status": "published"})
    local = {"backend": "sqlite_published_facts", "success": True,
             "facts": scoped, "published_only": True, "historical_only": True}
    # Publication is an explicit operator action. This read path asks the
    # provider for its scoped manuals and keeps the existing SQLite facts local.
    team = lookup(root, instance, service, [], query)
    try:
        same_environment = current_environment(Path(root), instance, service, live=True) == environment_id
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        same_environment = False
    if not same_environment or team.get("scope", result["scope"]) != result["scope"]:
        return {**result, "error": "The selected environment changed during knowledge retrieval; read its current scope again"}
    response = {**result, "success": team["success"], "facts": scoped,
                "manuals": team["manuals"], "local_memory": local, "team_knowledge": team}
    if not team["success"]:
        response["error"] = team.get("error", "OpenViking knowledge unavailable")
    return response
