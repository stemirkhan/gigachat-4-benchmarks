"""Run the ticket-history feature case through the shared project driver."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from frontend.run import run_frontend
from runner.run import AGENTS, DEFAULT_IMAGE, json_file, parse_deadline, sandbox


def evaluate(sandbox_id, folder):
    sandbox("exec", sandbox_id, "mkdir", "-p", "/job/.evaluation",
            check=True, capture_output=True, timeout=10)
    for name in ("test_history.py", "baseline_api.py"):
        sandbox("put", sandbox_id, str(HERE / "evaluator" / name), "/job/.evaluation/" + name,
                check=True, capture_output=True, timeout=30)
    with (folder / "history-evaluator.log").open("wb") as log:
        tested = sandbox("exec", sandbox_id, "python3", "/job/.evaluation/test_history.py",
                         "--project", "/job", "--output", "/job/history-results.json",
                         stdout=log, stderr=subprocess.STDOUT, timeout=180)
    raw = sandbox("exec", sandbox_id, "cat", "/job/history-results.json",
                  check=True, capture_output=True, text=True, timeout=10)
    receipt = json.loads(raw.stdout)
    receipt["returncode"] = tested.returncode
    json_file(folder / "history-results.json", receipt)
    return receipt


def run_development(args, *, services=True):
    return run_frontend(args, case="ticket_history", capture=evaluate, services=services)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("smoke", "live"))
    parser.add_argument("--agent", choices=AGENTS, default="opencode")
    parser.add_argument("--model", choices=("gigachat", "qwen"), default="gigachat")
    parser.add_argument("--reasoning", choices=("on", "off"), default="off")
    parser.add_argument("--deadline", type=parse_deadline)
    parser.add_argument("--timeout", type=int, default=720)
    parser.add_argument("--image", default=DEFAULT_IMAGE)
    parser.add_argument("--prepared", type=Path, default=HERE / ".work/input-20261129-v2")
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("Timeout must be positive")
    if args.mode == "live" and (args.deadline is None or args.deadline.timestamp() <= time.time()):
        parser.error("Live mode requires the rental deadline")
    args.deadline = args.deadline or datetime.fromtimestamp(time.time() + args.timeout + 600, timezone.utc)
    folder, result = run_development(args)
    receipt = folder / "history-results.json"
    tested = json.loads(receipt.read_text()) if receipt.exists() else {}
    if args.mode == "smoke":
        # The scripted model deliberately leaves the original service unchanged.
        return int(not (result["status"] == "finished" and result["build"] == "passed"
                        and tested.get("regression_passed") and not tested.get("history_passed")
                        and tested.get("errors") == [] and result["session_export"] == "saved"))
    return int(result["status"].startswith("environment_") or result["session_export"] != "saved")


if __name__ == "__main__":
    sys.exit(main())
