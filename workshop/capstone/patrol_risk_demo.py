"""Run the reference workbench's proactive patrol exercise in a dedicated process."""

import argparse
from contextlib import closing
import json
from os import environ
from pathlib import Path
import sys
import time

from local_model import serve as scripted_model
from workbench_config import load_model_environment

sys.path.insert(0, str(Path(__file__).resolve().parent / "patrol"))
from environment import demo_delay_enabled, read_alert, write_json
from fixture import respond as respond_to_patrol
from hermes_runtime import PATROL_SKILL, install_oncall_skill, open_sessions, ensure_loopback_no_proxy
from patrol import connect, inspect_service, model_connection
from prealert import ADVISORY_PREFIX, EVIDENCE_TOOL, SKILL_NAME, advisory_decision, assess_risk

SERVICE = "orders"
INSTANCE = "instance-b"


def checkpoint_view(record):
    observation = json.loads(record["observation"])
    return {key: observation[key] for key in ("p95_ms", "error_rate", "requests", "window_end")}


def respond(messages):
    """Follow the fixed advisory protocol using actual tool results for the wiring exercise."""
    turn = max(index for index, message in enumerate(messages) if message["role"] == "user")
    if not messages[turn]["content"].startswith(ADVISORY_PREFIX):
        return respond_to_patrol(messages)

    results = [json.loads(message["content"]) for message in messages[turn + 1:] if message["role"] == "tool"]
    if not results:
        return "skill_view", {"name": SKILL_NAME}
    if len(results) == 1 and results[0].get("success"):
        return EVIDENCE_TOOL, {}
    if len(results) != 2 or results[1].get("error"):
        return None, {"error": "The scripted model did not receive a complete advisory tool sequence"}

    evidence = results[1]
    baseline, current = evidence["baseline"], evidence["current"]
    risk, action, target = advisory_decision(evidence)
    details = {
        "observe": "按原计划继续观察。",
        "collect_readonly_evidence": "再取一段巡检窗口，并核对近期变更记录。",
        "review_rollback": "先核实所引用的变更，再由值班工程师评估回退。",
    }
    recommendation = {"action": action, "detail": details[action]}
    evidence_ids = [baseline["id"], current["id"]]
    if target:
        recommendation["change_id"] = target
        evidence_ids.append(target)
    return None, {
        "risk": risk, "evidence_ids": evidence_ids, "recommendation": recommendation,
        "summary": f"同一环境的 P95 从 {baseline['p95_ms']} ms 变为 {current['p95_ms']} ms。",
    }


def run(state, environment_state, *, offline=False):
    ensure_loopback_no_proxy()
    if state.resolve() == environment_state.resolve():
        raise ValueError("The patrol and HTTP environment require separate state directories")
    api_key = "local-fixture" if offline else environ.get("GLM_API_KEY", "").strip()
    if not api_key:
        raise ValueError("Set GLM_API_KEY for real inference or use --offline for a wiring exercise")
    model = "patrol-advisory-script" if offline else environ.get("GLM_MODEL") or "glm-5.2"
    mode = "local-script-model" if offline else "live"
    connection = scripted_model(respond) if offline else model_connection(False)
    state.mkdir(parents=True, exist_ok=True)
    status_path = state / "status.json"
    payload = dict(service=SERVICE, instance=INSTANCE, model=model, mode=mode)

    def publish(status, **fields):
        payload.update(status=status, **fields)
        write_json(status_path, payload)

    baseline = None
    advisory = None
    publish("waiting")
    with closing(connect(state)) as db, open_sessions(state) as sessions, connection as url:
        options = {"base_url": url, "api_key": api_key, "model": model}
        skill = install_oncall_skill(state, name=PATROL_SKILL)
        while True:
            try:
                record = inspect_service(sessions, db, SERVICE, environment_state, options, None,
                                         patrol_skill_sha=skill)
                current = checkpoint_view(record)
                scope = json.loads(record["observation"])["environment_id"]
                active_alert = read_alert(environment_state, SERVICE, environment_id=scope)
                # A window can still look healthy for the first few delayed
                # requests. Keep the last pre-change reference in that interval.
                if record["status"] == "healthy" and not demo_delay_enabled(environment_state, SERVICE, scope):
                    baseline = record
                    advisory = None
                    publish("monitoring", baseline=current, current=current, advisory=None, error=None)
                elif active_alert or current["error_rate"]:
                    publish("incident", current=current, advisory=advisory, error=None)
                elif baseline and record["status"] == "abnormal":
                    if advisory is None:
                        publish("assessing", current=current, error=None)
                        result = assess_risk(state, environment_state, SERVICE, baseline, record, options)
                        inbox = state / "advisories"
                        inbox.mkdir(exist_ok=True)
                        advisory = {**result, "delivered_at": time.time(), "mode": mode}
                        write_json(inbox / f"inspection-{record['id']}.json", advisory)
                    publish("handed_off", current=current, advisory=advisory, error=None)
                else:
                    publish("waiting", current=current, error=None)
            except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                print(str(exc).replace(api_key, "[redacted]"), flush=True)
                publish("retrying", error="本轮巡检或研判未完成，等待下一轮。")
            time.sleep(4)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--environment-state", type=Path, required=True)
    parser.add_argument("--offline", action="store_true", help="Use a local script to exercise Hermes and real HTTP")
    parser.add_argument("--env-file", type=Path, help="Load model settings from a local file")
    args = parser.parse_args()
    try:
        if not args.offline:
            load_model_environment(args.env_file)
        run(args.state.resolve(), args.environment_state.resolve(), offline=args.offline)
    except KeyboardInterrupt:
        pass
    except (OSError, RuntimeError, ValueError) as exc:
        raise SystemExit(str(exc)) from None
