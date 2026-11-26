"""Queue evaluated Skills for an isolated local trial without changing active patrols."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "patrol"))

from environment import load_json, write_json
from patrol import writer_lock

JOB_ID = re.compile(r"[a-f0-9]{16}")


def sealed_sources(root, evidence):
    def local_file(key):
        path = Path(evidence[key]).resolve(strict=True)
        if not path.is_relative_to(root):
            raise ValueError("Rollout evidence must belong to the running service")
        return path

    report = local_file("evaluation_evidence").read_bytes()
    if (sha256(report).hexdigest() != evidence["evaluation_sha256"]
            or json.loads(report) != evidence["evaluation"] or not evidence["evaluation"]["passed"]):
        raise ValueError("Rollout requires the saved passing evaluation and its original digest")
    for role, digest_field in (("stable", "baseline_sha256"), ("candidate", "candidate_sha256")):
        expected = evidence["evaluation"][digest_field]
        if sha256(local_file(f"{role}_skill").read_bytes()).hexdigest() != expected:
            raise ValueError(f"The {role} Skill differs from its evaluated digest")
    raw = local_file("development_evidence").read_bytes()
    sources = json.loads(raw)
    isolation = load_json(local_file("isolation_evidence"))
    if (sha256(raw).hexdigest() != isolation["development_evidence_sha256"]
            or sorted(row["session_id"] for row in sources.values()) != isolation["development_session_ids"]):
        raise ValueError("Rollout sources differ from the evaluated development sessions")
    return sources


def queue_release(root, job_id, evidence):
    """Write one immutable handoff for each learned batch."""
    root = Path(root).resolve()
    if not JOB_ID.fullmatch(job_id):
        raise ValueError("Invalid rollout job ID")
    sources = sealed_sources(root, evidence)
    queue = root / "rollout" / "queue"
    queue.mkdir(parents=True, exist_ok=True)
    path = queue / f"{job_id}.json"
    record = {"job_id": job_id, "candidate": evidence, "source_batch": sources, "queued_at": time.time()}
    with NamedTemporaryFile(mode="w", dir=queue, encoding="utf-8") as pending:
        json.dump(record, pending, ensure_ascii=False)
        pending.flush()
        try:
            os.link(pending.name, path)
        except FileExistsError:
            prior = load_json(path)
            digests = ("baseline_sha256", "candidate_sha256", "suite_sha256")
            if (prior["source_batch"] != sources
                    or any(prior["candidate"]["evaluation"][field] != evidence["evaluation"][field]
                           for field in digests)):
                raise ValueError("A rollout job with this ID already has different inputs") from None
    return str(path.relative_to(root))


def run_job(root, path, run):
    from rollout import exercise_release

    subject = path.stem
    status_path = run / "status.json"
    status = {"job_id": subject, "status": "running", "queue_item": str(path.relative_to(root))}
    write_json(status_path, status)
    try:
        job = load_json(path)
        if job["job_id"] != subject or sealed_sources(root, job["candidate"]) != job["source_batch"]:
            raise ValueError("The queued job differs from the development evidence")
        report = exercise_release(run, job["candidate"])
        status.update(status="complete", report="report.json", routing="route.json",
                      stable_sha256=report["stable_sha256"], candidate_sha256=report["candidate_sha256"])
    except KeyboardInterrupt:
        status.update(status="interrupted")
        raise
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
        status.update(status="failed", error=f"{type(error).__name__}: {error}")
    finally:
        write_json(status_path, {**status, "finished_at": time.time()})


def mark_interrupted(root, runs):
    for run in runs.iterdir():
        if not JOB_ID.fullmatch(run.name) or run.is_symlink() or not run.is_dir():
            continue
        status_path = run / "status.json"
        try:
            status = load_json(status_path)
        except FileNotFoundError:
            status = {}
        if status.get("status") not in (None, "running"):
            continue
        write_json(status_path, {
            "job_id": run.name,
            "queue_item": str((root / "rollout" / "queue" / f"{run.name}.json").relative_to(root)),
            **status,
            "status": "interrupted",
            "reason": "trial_worker_restarted_before_completion",
            "finished_at": time.time(),
        })


def serve(root):
    state = root / "rollout"
    queue, runs = state / "queue", state / "runs"
    queue.mkdir(parents=True, exist_ok=True)
    runs.mkdir(exist_ok=True)
    with writer_lock(state, "worker.sqlite", timeout=1):
        mark_interrupted(root, runs)
        while True:
            for path in sorted(queue.glob("*.json")):
                if JOB_ID.fullmatch(path.stem) and not path.is_symlink() and path.is_file():
                    run = runs / path.stem
                    if not run.exists():
                        run.mkdir()
                        run_job(root, path, run)
            time.sleep(.5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--service-root", type=Path, required=True)
    try:
        serve(parser.parse_args().service_root.resolve())
    except KeyboardInterrupt:
        sys.exit(130)
