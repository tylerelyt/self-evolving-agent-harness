"""Generate a staging Skill and score a frozen suite in a separate process."""

from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
PATROL = HERE / "patrol"
if str(PATROL) not in sys.path:
    sys.path.insert(0, str(PATROL))

from environment import classify, read_alert, write_json
from fleet import FAULTS, SEED, TARGETS, patrol_round, process, set_faults, sha256, wait_for_metrics
from hermes_runtime import ONCALL_SKILL, ensure_loopback_no_proxy
from skillclaw_evolve import evolve, release


def _offline_options(options):
    endpoint = urlsplit(options["base_url"])
    if (
        endpoint.scheme != "http" or endpoint.hostname != "127.0.0.1"
        or not endpoint.port or endpoint.username is not None
        or options["api_key"] != "local-fixture"
    ):
        raise ValueError("The rollout rehearsal requires the capstone loopback model")
    return {key: options[key] for key in ("base_url", "api_key", "model")}


def scorer_digest():
    return sha256(PATROL / "fleet_eval.py")


def _development_sources(root, options):
    root.mkdir()
    receivers = {alias: root / "receivers" / alias for alias in TARGETS}
    environments = {alias: root / "environments" / alias for alias in TARGETS}
    stable_sha = sha256(SEED)
    skillhub = root / "skillhub"
    write_json(root / "seed-release.json", release(skillhub, SEED, stable_sha, receivers))
    stable = skillhub / "versions" / stable_sha / ONCALL_SKILL / "SKILL.md"

    with ExitStack() as services:
        for state in environments.values():
            state.mkdir(parents=True)
            services.enter_context(process("environment.py", state, state / "environment.log", "serve"))
        wait_for_metrics(
            environments,
            lambda _alias, metrics: metrics["requests"] >= 25
            and metrics["error_rate"] == 0 and classify(metrics) == "healthy",
        )
        injected = set_faults(environments, FAULTS[0], cleanup=services)
        wait_for_metrics(
            environments,
            lambda alias, metrics: metrics["window_end"] >= injected[alias]
            and classify(metrics) == "abnormal"
            and read_alert(environments[alias], TARGETS[alias], environment_id=metrics["environment_id"])
            is not None,
        )
        collection = root / "collection"
        _, archives = patrol_round(collection, environments, receivers, stable_sha, options, False, scoped=True)
    return stable, collection, archives


def _json_digest(value):
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _evaluate_job(root, stable, candidate, options):
    # Only the evaluator imports the fixture objects and materializes their truth.
    from fleet_eval import CASES, evaluate

    ensure_loopback_no_proxy()
    root.mkdir()
    manifest = {
        "schema": "capstone-rollout-held-out-v1",
        "scorer_source_sha256": scorer_digest(),
        "cases": [{"name": case.name, "fixture": case.fixture()} for case in CASES],
    }
    manifest_path = root / "frozen-suite.json"
    write_json(manifest_path, manifest)
    suite_sha = sha256(manifest_path)
    result = evaluate(root, stable, candidate, _offline_options(options), cases=CASES)
    if suite_sha != sha256(manifest_path):
        raise RuntimeError("The frozen suite changed during evaluation")
    for row in result["cases"]:
        row["fixture_sha256"] = _json_digest(row["fixture"])
    result.update(suite_sha256=suite_sha, scorer_source_sha256=manifest["scorer_source_sha256"])
    write_json(root / "evaluation.json", result)


def prepare_candidate(root: Path, options: dict) -> dict:
    """Return one sealed candidate plus independent evaluation of the same bytes."""
    options = _offline_options(options)
    ensure_loopback_no_proxy()
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    if (root / "held-out").exists():
        raise ValueError("Use a fresh rehearsal directory for the held-out evaluation")
    scorer_sha = scorer_digest()
    stable, collection, archives = _development_sources(root / "development", options)

    # Native SkillClaw receives exactly the captured archives and parent Skill.
    # Its deterministic responder has no model tools or external provider calls.
    staging = root / "staging"
    candidate, evolution = evolve(staging, stable, archives)
    if candidate is None:
        raise RuntimeError(f"Could not seal a staging candidate. See {staging / 'evolution.json'}")
    return evaluate_staged(
        root, stable, candidate, evolution, options, scorer_sha256=scorer_sha,
        development_evidence=collection / "patrol-evidence.json",
    )


def evaluate_staged(root, stable, candidate, evolution, options, *, scorer_sha256, development_evidence):
    """Score the exact staged candidate against fixtures unavailable to the generator."""
    options = _offline_options(options)
    ensure_loopback_no_proxy()
    root, stable, candidate, development_evidence = (
        Path(path).resolve() for path in (root, stable, candidate, development_evidence)
    )
    held_out = root / "held-out"
    if held_out.exists():
        raise ValueError("Use a fresh held-out evaluation directory")
    if (evolution["status"] != "candidate" or not evolution["scripted_model"]
            or sha256(stable) != evolution["baseline_sha256"]
            or sha256(candidate) != evolution["candidate_sha256"]
            or scorer_digest() != scorer_sha256):
        raise RuntimeError("The staged candidate or scorer differs from the sealed local inputs")

    manifest = evolution["queue_manifest"]
    manifest_path = Path(manifest["path"])
    if sha256(manifest_path) != manifest["sha256"]:
        raise RuntimeError("The development queue differs from the SkillClaw receipt")
    queue = json.loads(manifest_path.read_text(encoding="utf-8"))
    sources = sorted(row["session_id"] for row in queue)
    feedback_bytes = development_evidence.read_bytes()
    feedback = json.loads(feedback_bytes)
    feedback_sha256 = hashlib.sha256(feedback_bytes).hexdigest()
    source_scopes = {instance: proof.get("incident", proof) for instance, proof in feedback.items()}
    if (not sources or len(sources) != len(set(sources))
            or sources != sorted(manifest["session_ids"])
            or len(source_scopes) != len(queue)
            or any(source_scopes[row["instance"]]["session_id"] != row["session_id"]
                   or source_scopes[row["instance"]]["skill_sha256"] != evolution["baseline_sha256"]
                   for row in queue)):
        raise RuntimeError("The source evidence does not match the SkillClaw queue")

    with (root / "evaluation.log").open("w", encoding="utf-8") as log:
        subprocess.run(
            [sys.executable, "-B", str(Path(__file__).resolve()), "--evaluate",
             str(held_out), str(stable), str(candidate)],
            input=json.dumps(options), text=True, stdout=log, stderr=subprocess.STDOUT,
            check=True, timeout=180,
        )
    evaluation_path = held_out / "evaluation.json"
    evaluation_bytes = evaluation_path.read_bytes()
    evaluation = json.loads(evaluation_bytes)
    if (
        evaluation["baseline_sha256"] != evolution["baseline_sha256"]
        or evaluation["candidate_sha256"] != evolution["candidate_sha256"]
        or evaluation["candidate_sha256"] != sha256(candidate)
        or evaluation["scorer_source_sha256"] != scorer_sha256
        or sha256(development_evidence) != feedback_sha256
        or sha256(manifest_path) != manifest["sha256"]
    ):
        raise RuntimeError("The evaluator used a different version or scorer from the sealed run")

    scored = [
        row[arm]["session_id"]
        for row in evaluation["cases"] for arm in ("baseline", "candidate")
        if "session_id" in row[arm]
    ]
    if (len(set(scored)) != len(scored) or set(sources).intersection(scored)
            or evaluation["passed"] and len(scored) != 2 * len(evaluation["cases"])):
        raise RuntimeError("Development and held-out sessions must be independent")
    isolation_path = root / "isolation.json"
    generator_inputs = ["parent Skill", "native development archives"]
    if evolution.get("engineering_analysis"):
        generator_inputs.append("engineering analysis of the same source incidents")
    write_json(isolation_path, {
        "generator": "SkillClaw native validated staging with a tool-free scripted responder",
        "generator_inputs": generator_inputs,
        "generation_queue": manifest,
        "development_evidence": str(development_evidence),
        "development_evidence_sha256": feedback_sha256,
        "held_out_materialized_after_candidate": True,
        "evaluator": "separate process, pinned fleet_eval.py",
        "held_out_suite": str(held_out / "frozen-suite.json"),
        "held_out_suite_sha256": evaluation["suite_sha256"],
        "scorer_source_sha256_before_generation": scorer_sha256,
        "development_session_ids": sources,
        "held_out_session_ids": scored,
        "isolation_scope": "The generator receives no evaluator data. Trusted local programs share the filesystem.",
    })
    return {
        "stable_skill": str(stable),
        "candidate_skill": str(candidate),
        "development_evidence": str(development_evidence),
        "evolution_evidence": str(manifest_path.with_name("evolution.json")),
        "evaluation_evidence": str(evaluation_path),
        "evaluation_sha256": hashlib.sha256(evaluation_bytes).hexdigest(),
        "isolation_evidence": str(isolation_path),
        "evaluation": evaluation,
    }


if __name__ == "__main__":
    if len(sys.argv) != 5 or sys.argv[1] != "--evaluate":
        raise SystemExit("Use the integrated rollout rehearsal entry point")
    _evaluate_job(*(Path(path) for path in sys.argv[2:]), json.load(sys.stdin))
