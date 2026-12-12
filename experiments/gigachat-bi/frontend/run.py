"""Run the frontend task in a fresh OpenSandbox and preserve its build and session."""

import argparse
from contextlib import nullcontext
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[1]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "runner"))

from run import AGENTS, DEFAULT_IMAGE, WORK, attempt_name, check_model, export_session, json_file, parse_deadline, private_services, sandbox
from score import final_message, score


USAGE_FIELDS = (
    "model_requests", "auxiliary_requests", "length_finishes", "reasoning_only_length_finishes",
    "http_error_responses", "input_tokens_recorded", "output_tokens_recorded",
    "cached_input_tokens_recorded", "requests_with_usage", "usage_complete",
)


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def prepared_input(case="frontend", prepared=None):
    if case == "frontend":
        template = HERE / ".work/frontend-template.tar.gz"
        task = HERE / "task.txt"
        manifest_path = HERE / ".work/frontend-template.json"
    else:
        prepared = prepared or ROOT / "development/.work/input-20261129-v2"
        template = prepared / "development-template.tar.gz"
        task = prepared / "task.txt"
        manifest_path = prepared / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    if digest(template) != manifest["template_sha256"] or digest(task) != manifest["task_sha256"]:
        raise ValueError("The frontend archive or task differs from its prepared manifest")
    return template, task.read_text().strip(), manifest


def unpack(sandbox_id, template, folder):
    uploaded = sandbox("put", sandbox_id, str(template), "/job/project.tar.gz",
                       capture_output=True, text=True, timeout=180, check=True)
    (folder / "upload.log").write_text(uploaded.stdout + uploaded.stderr)
    script = (
        "import hashlib,tarfile; from pathlib import Path; "
        "p=Path('/job/project.tar.gz'); "
        f"assert hashlib.file_digest(p.open('rb'),'sha256').hexdigest()=={digest(template)!r}; "
        "tarfile.open(p,'r:gz').extractall('/job',filter='data')"
    )
    sandbox("exec", sandbox_id, "python3", "-c", script,
            capture_output=True, text=True, timeout=60, check=True)


def start_api(sandbox_id):
    script = """
import json
from pathlib import Path
import subprocess
import time
from urllib.request import urlopen

with Path('/job/api.log').open('ab') as log:
    process = subprocess.Popen(
        ['python3', '/job/api/server.py', '--db', '/tmp/frontend-tickets.sqlite3',
         '--static-dir', '/job/dist'], stdin=subprocess.DEVNULL,
        stdout=log, stderr=log, start_new_session=True,
    )
Path('/job/api.pid').write_text(str(process.pid))
until = time.monotonic() + 8
while time.monotonic() < until:
    if process.poll() is not None:
        raise RuntimeError('The supplied tickets API exited before readiness')
    try:
        with urlopen('http://127.0.0.1:8000/api/users', timeout=1) as reply:
            if reply.status == 200 and len(json.load(reply)['users']) == 3:
                print('The supplied tickets API is ready')
                break
    except OSError:
        time.sleep(0.2)
else:
    raise RuntimeError('The supplied tickets API did not become ready')
"""
    sandbox("exec", sandbox_id, "python3", "-c", script,
            capture_output=True, text=True, timeout=18, check=True)


def execute(sandbox_id, args, endpoint, task, folder, seconds):
    with (folder / "stdout.log").open("wb") as out, (folder / "stderr.log").open("wb") as err:
        result = sandbox(
            "exec", sandbox_id, "timeout", "--kill-after=4s", f"{math.ceil(seconds)}s", "env",
            "BI_MCP_ENABLED=0", "python3", "/opt/run_agent.py", getattr(args, "agent", "opencode"),
            endpoint, args.model, task,
            stdout=out, stderr=err, timeout=seconds + 8,
        )
    return result.returncode


def run_frontend(args, *, capture=None, services=True, case="frontend"):
    """Run one attempt. capture(sandbox_id, folder) may record browser artifacts before deletion.

    A capture callback can use OpenSandbox exec while the API serves the built
    frontend at 127.0.0.1:8000 inside the sandbox. Return JSON-serializable facts.
    services=False lets an enclosing rental reuse runner.private_services().
    """
    agent = getattr(args, "agent", "opencode")
    if agent not in AGENTS:
        raise ValueError(f"Unsupported agent: {agent}")
    attempt_id = attempt_name(args, f"{case.replace('_', '-')}-{args.mode}-{args.model}-{agent}")
    folder = WORK / "attempts" / attempt_id
    folder.mkdir(mode=0o700, parents=True)
    setup_started = time.monotonic()
    started = None
    sandbox_id = None
    status = "environment_error"
    detail = None
    exit_code = None
    build_status = "not_run"
    capture_status = "pending"
    session_status = None
    duration = None
    setup_duration = None
    endpoint = f"http://inference:8080/r/{attempt_id}/v1"
    deadline = args.deadline.timestamp()
    json_file(folder / "settings.json", {
        "mode": args.mode, "model": args.model, "agent": agent, "case": case,
        "protocol": 3, "reasoning": args.reasoning == "on", "deadline": deadline,
        "timeout_s": args.timeout, "image": args.image,
        "repeat": getattr(args, "repeat", 1),
        **({"tool_probe": args.tool_probe} if getattr(args, "tool_probe", None) else {}),
    })
    try:
        template, task, manifest = prepared_input(case, getattr(args, "prepared", None))
        settings = json.loads((folder / "settings.json").read_text())
        settings.update(task=task, task_sha256=manifest["task_sha256"],
                        template_sha256=manifest["template_sha256"], source_sha256=manifest["source_sha256"])
        json_file(folder / "settings.json", settings)
        json_file(folder / "template.json", manifest)
        if deadline - time.time() < args.timeout + 240:
            status = "skipped_deadline"
        else:
            if args.mode == "live":
                check_model(args.model)
            context = private_services(folder) if services else nullcontext()
            with context:
                try:
                    created = sandbox("create", "--trial", attempt_id, args.image, capture_output=True, text=True, check=True, timeout=60)
                    sandbox_id = created.stdout.strip().splitlines()[-1]
                    json_file(folder / "sandbox.json", {"id": sandbox_id})
                    unpack(sandbox_id, template, folder)
                    if case == "frontend":
                        start_api(sandbox_id)
                    setup_duration = round(time.monotonic() - setup_started, 3)
                    started = time.monotonic()
                    seconds = min(args.timeout, deadline - time.time() - 180)
                    if seconds <= 0:
                        status = "skipped_deadline"
                    else:
                        json_file(folder / "agent-start.json", {"time": time.time()})
                        exit_code = execute(sandbox_id, args, endpoint, task, folder, seconds)
                        status = {0: "finished", 124: "timeout", 137: "timeout"}.get(exit_code, "agent_error")
                        duration = round(time.monotonic() - started, 3)
                        build_seconds = min(120, deadline - time.time() - 70)
                        if build_seconds > 0:
                            with (folder / "build.log").open("wb") as log:
                                check_command = ("cd /job && npm run build" if case == "frontend" else
                                                 "cd /job && python3 -m unittest discover -s tests -v")
                                result = sandbox("exec", sandbox_id, "sh", "-c", check_command,
                                                 stdout=log, stderr=subprocess.STDOUT, timeout=build_seconds)
                            build_status = "passed" if result.returncode == 0 else "failed"
                        else:
                            build_status = "skipped_deadline"
                        if capture is not None and (build_status == "passed" or case == "ticket_history"):
                            capture_status = "running"
                            browser = capture(sandbox_id, folder)
                            json_file(folder / ("browser.json" if case == "frontend" else "acceptance.json"), browser)
                            capture_status = "recorded"
                except subprocess.TimeoutExpired:
                    if started is None:
                        status = "environment_timeout"
                    elif build_status == "not_run" and duration is not None:
                        build_status = "timeout"
                    elif capture_status == "running":
                        capture_status = "timeout"
                    else:
                        status = "timeout"
                        duration = round(time.monotonic() - started, 3)
                finally:
                    if sandbox_id is not None:
                        try:
                            session_status = export_session(sandbox_id, folder)
                        finally:
                            try:
                                removed = sandbox("delete", sandbox_id, capture_output=True, text=True, timeout=25)
                                if removed.returncode:
                                    detail = f"Sandbox deletion returned {removed.returncode}: {removed.stderr.strip()}"
                            except (OSError, subprocess.TimeoutExpired) as error:
                                detail = f"Sandbox deletion failed: {error}"
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as error:
        text = str(getattr(error, "stderr", None) or error)
        detail = text if detail is None else detail + "\n" + text
        if capture_status == "running":
            capture_status = "error"
        elif started is None:
            status = "environment_error"
        else:
            status = "execution_error"
    finally:
        execution = {
            "sandbox_id": sandbox_id, "status": status, "returncode": exit_code, "error": detail,
            "duration_s": duration, "setup_duration_s": setup_duration,
            "elapsed_with_setup_s": round(time.monotonic() - setup_started, 3),
            "session_export": session_status,
        }
        json_file(folder / "execution.json", execution)
        measured = score(folder, write=False)
        message = final_message(folder, agent)
        (folder / "final-message.txt").write_text(message)
        result = {
            "case": case, "mode": args.mode, "model": args.model, "agent": agent,
            "status": status, "duration_s": duration, "setup_duration_s": setup_duration,
            "build": build_status, "browser_capture": capture_status if case == "frontend" else "not_applicable",
            "functional_review": "pending",
            "session_export": session_status, **{field: measured[field] for field in USAGE_FIELDS},
        }
        json_file(folder / ("frontend-result.json" if case == "frontend" else "development-result.json"), result)
        print(json.dumps({"attempt": str(folder), **result}, ensure_ascii=False), flush=True)
    return folder, result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("smoke", "live"))
    parser.add_argument("--agent", choices=AGENTS, default="opencode")
    parser.add_argument("--model", choices=("gigachat", "qwen"), default="gigachat")
    parser.add_argument("--reasoning", choices=("on", "off"), default="off")
    parser.add_argument("--deadline", type=parse_deadline)
    parser.add_argument("--timeout", type=int, default=720)
    parser.add_argument("--image", default=DEFAULT_IMAGE)
    parser.add_argument("--capture", action="store_true", help="Record the rendered build using Playwright CLI")
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("Timeout must be positive")
    if args.mode == "live" and (args.deadline is None or args.deadline.timestamp() <= time.time()):
        parser.error("Live mode requires the rental's explicit future deadline")
    if args.deadline is None:
        args.deadline = datetime.fromtimestamp(time.time() + args.timeout + 600, timezone.utc)
    callback = None
    if args.capture:
        from capture import capture
        callback = capture
    _, result = run_frontend(args, capture=callback)
    return int(not (result["status"] == "finished" and result["build"] == "passed"
                    and result["session_export"] == "saved"))


if __name__ == "__main__":
    sys.exit(main())
