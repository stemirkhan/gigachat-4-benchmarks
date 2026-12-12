"""Prepare frozen BI cases and execute a model's planned attempts in clean sandboxes."""

import argparse
from argparse import Namespace
import csv
import fcntl
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runner"))
from control import digest, run_control
from run import AGENTS, DEFAULT_IMAGE, check_model, json_file, private_services, run_attempt
from score import OBJECT_FIELDS
import calibration
if __package__:
    from .cases import CASE_IDS, SETUP_CASE_ID, TASK, generate
    from .fixture import install, prepare
else:
    from cases import CASE_IDS, SETUP_CASE_ID, TASK, generate
    from fixture import install, prepare

PRIMARY_AGENT = "opencode"


def load_case(path):
    return json.loads(path.read_text())


def control_input(case):
    parts = [TASK, "SQL отчёта monthly_payments", case["report_sql"]]
    for name, rows in case["tables"].items():
        if rows:
            stream = io.StringIO()
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
            parts.extend([f"public.{name} (CSV)", stream.getvalue()])
    prompt = "\n\n".join(parts)
    return {"prompt": prompt, "prompt_sha256": digest(prompt), "expected": case["expected"], "check_context": True,
            "case_id": case["case_id"]}


def prepare_inputs(folder):
    prepare(folder / "cases")
    for case_id in (SETUP_CASE_ID, *CASE_IDS):
        case = load_case(folder / "cases" / f"{case_id}.json")
        destination = folder / f"{case_id}-control.json"
        snapshot = control_input(case)
        if destination.exists() and load_case(destination) != snapshot:
            raise ValueError("A frozen control input already has different content")
        if not destination.exists():
            json_file(destination, snapshot)
    plan = {"version": 4, "agents": list(AGENTS), "reasoning_modes": [False, True], "cases": list(CASE_IDS),
            "repeats": 2, "models": ["gigachat", "qwen"], "attempt_timeout_s": 720,
            "calibration_timeout_s": 120, "control_timeout_s": 360,
            "reasoning_rule": "measure both modes separately with two independent repeats each",
            "case_sha256": {case_id: hashlib.sha256((folder / "cases" / f"{case_id}.json").read_bytes()).hexdigest()
                            for case_id in (SETUP_CASE_ID, *CASE_IDS)}}
    if (folder / "plan.json").exists() and load_case(folder / "plan.json") != plan:
        raise ValueError("The frozen plan has changed")
    json_file(folder / "plan.json", plan)
    return plan


def verify_inputs(folder):
    plan = load_case(folder / "plan.json")
    fixed = {"version": 4, "agents": list(AGENTS), "reasoning_modes": [False, True],
             "cases": list(CASE_IDS), "repeats": 2,
             "models": ["gigachat", "qwen"], "attempt_timeout_s": 720,
             "calibration_timeout_s": 120, "control_timeout_s": 360}
    if any(plan.get(key) != value for key, value in fixed.items()):
        raise ValueError("The frozen schedule differs from the supported protocol")
    if set(plan["case_sha256"]) != {SETUP_CASE_ID, *CASE_IDS}:
        raise ValueError("The frozen case list is incomplete")
    for case_id, expected in plan["case_sha256"].items():
        path = folder / "cases" / f"{case_id}.json"
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError(f"Frozen case changed: {case_id}")
        if load_case(folder / f"{case_id}-control.json") != control_input(load_case(path)):
            raise ValueError(f"Frozen control changed: {case_id}")
    return plan


def tuning(folder, model, *, dry_run=False):
    verify_inputs(folder)
    outputs = {}
    for reasoning in (False, True):
        name = "on" if reasoning else "off"
        outputs[name] = run_control(folder / f"{SETUP_CASE_ID}-control.json", model,
                                    folder / f"{model}-setup-{name}", 180, dry_run,
                                    reasoning=reasoning)
    return outputs


def choose_reasoning(folder):
    summaries = []
    completed = 0
    for mode in ("off", "on"):
        rows = [load_case(folder / f"{model}-setup-{mode}/result.json") for model in ("gigachat", "qwen")]
        if any(row["status"] == "dry_run" for row in rows):
            raise ValueError("Mode selection requires real model responses")
        usable = sum(row["status"] == "finished" for row in rows)
        completed += usable
        summaries.append({"mode": mode, "correct": sum(row.get("structured_pass", False) for row in rows),
                          "completed": usable, "duration_s": sum(row["duration_s"] for row in rows)})
    winner = min(summaries, key=lambda row: (-row["completed"], -row["correct"],
                                           row["duration_s"], row["mode"] != "off"))
    if completed == 0:
        raise ValueError("Neither setup mode completed an API control request")
    selection = {"reasoning": winner["mode"] == "on", "measurements": summaries, "selected_before_test": True}
    json_file(folder / "selection.json", selection)
    return selection


def args_for(model, mode, deadline, reasoning):
    return Namespace(model=model, mode=mode, image=DEFAULT_IMAGE, timeout=90 if mode == "smoke" else 720,
                     deadline=deadline, reasoning=reasoning)


def run_series(folder, model, mode, deadline, *, agents=None, reasoning=None, case_ids=None, repeats=None):
    with (ROOT / ".work/suite-run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if agents is None and reasoning is None and case_ids is None and repeats is None:
            return _run_series(folder, model, mode, deadline)
        return _run_series(folder, model, mode, deadline, agents=agents, reasoning=reasoning,
                           case_ids=case_ids, repeats=repeats)


def _run_series(folder, model, mode, deadline, *, agents=None, reasoning=None, case_ids=None, repeats=None):
    plan = verify_inputs(folder)
    case_ids = tuple(plan["cases"] if case_ids is None else case_ids)
    repeats = plan["repeats"] if repeats is None else repeats
    if not case_ids or len(set(case_ids)) != len(case_ids) or set(case_ids) - set(plan["cases"]):
        raise ValueError("Select unique cases from the frozen input manifest")
    if type(repeats) is not int or not 1 <= repeats <= plan["repeats"]:
        raise ValueError("Repeat count exceeds the frozen input protocol")
    if reasoning is None:
        selection = load_case(folder / "selection.json") if mode == "live" else {"reasoning": False}
        reasoning = selection["reasoning"]
    agents = tuple(agents or plan["agents"])
    if len(set(agents)) != len(agents) or any(agent not in AGENTS for agent in agents):
        raise ValueError("Select unique supported agent shells")
    params = args_for(model, mode, deadline, reasoning)
    output = folder / "runs" / (mode + "-" + model + "-" + uuid.uuid4().hex[:12])
    output.mkdir(parents=True)
    json_file(output / "series-plan.json", {"case_ids": case_ids, "repeats": repeats,
                                           "agents": agents, "reasoning": params.reasoning,
                                           "model": model, "mode": mode})
    receipts = []
    if mode == "live":
        for case_id in case_ids:
            if time.time() + plan["control_timeout_s"] + 30 > deadline.timestamp():
                json_file(output / f"{case_id}-direct-skipped.json", {"status": "skipped_deadline"})
                continue
            result = run_control(folder / f"{case_id}-control.json", model,
                                 output / f"{case_id}-direct", plan["control_timeout_s"],
                                 reasoning=params.reasoning)
            print(json.dumps({"phase": "direct_control", "case_id": case_id, "model": model,
                              "status": result["status"]}), flush=True)
    with private_services() as probe_file:
        # Every selected shell has its own independent setup check.
        setup_receipt = install(folder / "cases" / f"{SETUP_CASE_ID}.json")
        json_file(output / "setup-fixture.json", setup_receipt)
        ready = {}
        for agent in agents:
            if time.time() + 200 > deadline.timestamp():
                receipts.append({"agent": agent, "phase": "calibration", "status": "skipped_deadline"})
                continue
            nonce = uuid.uuid4().hex
            attempt, result = run_attempt(params, agent, calibration.prompt(nonce),
                                          nonce=nonce, probe_file=probe_file)
            receipts.append({"agent": agent, "phase": "calibration", "attempt": str(attempt), **result})
            json_file(output / "series.json", receipts)
            ready[agent] = result["ready"]
        for repeat in range(1, repeats + 1):
            for case_id in case_ids:
                case = load_case(folder / "cases" / f"{case_id}.json")
                for agent in agents:
                    row = {"case_id": case_id, "repeat": repeat, "phase": "bi", "agent": agent,
                           "reasoning": params.reasoning}
                    if not ready.get(agent, False):
                        receipts.append({**row, "status": "skipped_calibration"})
                    elif time.time() + params.timeout + 180 > deadline.timestamp():
                        receipts.append({**row, "status": "skipped_deadline"})
                    else:
                        case["fixture"] = install(folder / "cases" / f"{case_id}.json")
                        json_file(output / f"{case_id}-{agent}-repeat-{repeat}-fixture.json", case["fixture"])
                        attempt, result = run_attempt(params, agent, TASK, case=case, repeat=repeat)
                        receipts.append({**row, "attempt": str(attempt),
                                         **{key: value for key, value in result.items() if key not in OBJECT_FIELDS}})
                    json_file(output / "series.json", receipts)
    json_file(output / "series.json", receipts)
    print(json.dumps({"series": str(output), "mode": mode, "model": model}))
    tested = [row for row in receipts if row["phase"] == "bi"]
    expected_count = len(case_ids) * repeats * len(agents)
    captured = (len(tested) == expected_count and all(row.get("attempt") and not row["status"].startswith("environment_")
                                       and (Path(row["attempt"]) / "session.json").is_file() for row in tested))
    return bool(captured and (mode != "smoke" or all(row["status"] == "finished" and row.get("structured_pass")
                                                   for row in tested)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("prepare").add_argument("folder", type=Path)
    for action in ("tune", "run"):
        command = sub.add_parser(action)
        command.add_argument("folder", type=Path)
        command.add_argument("--model", required=True, choices=("gigachat", "qwen"))
        if action == "tune":
            command.add_argument("--dry-run", action="store_true")
        else:
            command.add_argument("--mode", choices=("smoke", "live"), default="smoke")
            command.add_argument("--deadline", type=datetime.fromisoformat)
            command.add_argument("--agents", nargs="+", choices=AGENTS)
            command.add_argument("--reasoning", choices=("on", "off"))
            command.add_argument("--case-ids", nargs="+", choices=CASE_IDS)
            command.add_argument("--repeats", type=int)
    sub.add_parser("select").add_argument("folder", type=Path)
    args = parser.parse_args()
    folder = args.folder.resolve()
    if args.action == "prepare":
        print(json.dumps(prepare_inputs(folder)))
    elif args.action == "tune":
        print(json.dumps(tuning(folder, args.model, dry_run=args.dry_run)))
    elif args.action == "select":
        print(json.dumps(choose_reasoning(folder)))
    else:
        if args.mode == "live":
            if args.deadline is None or args.deadline.tzinfo is None:
                parser.error("Live runs need the rental's explicit timezone-aware deadline")
            check_model(args.model)
        deadline = args.deadline or datetime.fromtimestamp(time.time() + 3600, timezone.utc)
        reasoning = None if args.reasoning is None else args.reasoning == "on"
        return int(not run_series(folder, args.model, args.mode, deadline, agents=args.agents, reasoning=reasoning,
                                  case_ids=args.case_ids, repeats=args.repeats))
    return 0


if __name__ == "__main__":
    sys.exit(main())
