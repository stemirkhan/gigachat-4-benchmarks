"""Run Superset requests through fresh OpenSandbox workspaces and save each attempt locally."""

import argparse
import contextlib
import hashlib
import json
import math
import os
import re
import shlex
import subprocess
import sys
import tarfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from gateway import TunnelConnection
import calibration
from score import OBJECT_FIELDS, score

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / ".work"
SANDBOX = ROOT / "sandbox"
AGENTS = ("pi", "opencode", "dsh", "hermes", "goose")
NETWORK = "gigachat-agent-net"
DEFAULT_IMAGE = "localhost/studio-gigachat-bi-agents:local"


def check_model(model):
    path = WORK / "upstream" / "llama.sock"
    with contextlib.closing(TunnelConnection("localhost", timeout=8, path=path)) as connection:
        connection.request("GET", "/v1/models")
        response = connection.getresponse()
        if response.status != 200 or model not in {item["id"] for item in json.load(response)["data"]}:
            raise RuntimeError(f"The model in the SSH tunnel does not advertise alias {model}")


def sandbox(*args, **options):
    command = [str(SANDBOX / ".work" / "venv" / "bin" / "python"), "ctl.py", *args]
    for trial in range(3):
        try:
            return subprocess.run(command, cwd=SANDBOX, **options)
        except subprocess.CalledProcessError as error:
            # Podman can close the archive pipe during execd distribution.
            # OpenSandbox rolls back this failed create before returning 500.
            # No agent command has run, so only this specific startup failure is retryable.
            if (not args or args[0] != "create" or trial == 2
                    or "SANDBOX_EXECD_DISTRIBUTION_FAILED" not in str(error.stderr or "")):
                raise
            print(f"OpenSandbox execd distribution failed before agent start; create retry {trial + 1}/2",
                  file=sys.stderr, flush=True)
            time.sleep(1)


def attempt_name(args, prefix):
    name = getattr(args, "attempt_id", None) or (prefix + "-" + uuid.uuid4().hex[:12])
    if not re.fullmatch(r"[a-z0-9-]{1,80}", name):
        raise ValueError("Invalid trial ID for the inference gateway")
    return name


@contextlib.contextmanager
def private_services(owner=None):
    work_dir = WORK.resolve()
    work_dir.mkdir(mode=0o700, exist_ok=True)
    stdout = work_dir / "gateway.log"
    control = work_dir / "upstream"
    control.mkdir(mode=0o700, exist_ok=True)
    addr = control / f"superset-{uuid.uuid4().hex[:8]}.sock"
    gateway = []
    probe_file = addr.with_suffix(".probe")
    bridge = subprocess.Popen([sys.executable, str(ROOT / "runner" / "bridge.py"), "host", str(addr), "15008",
                               "--probe-file", str(probe_file)])
    try:
        for _ in range(40):
            if addr.is_socket():
                break
            if bridge.poll() is not None:
                raise RuntimeError("The Superset bridge could not start")
            time.sleep(0.1)
        else:
            raise RuntimeError("The Superset bridge did not create its socket")
        name = "gigachat-bi-inference-" + uuid.uuid4().hex[:8]
        if owner is not None:
            json_file(owner / "bridge.json", {"container": name, "socket": addr.name})
        path = f"/runtime/upstream/{addr.name}"
        script = f"python /code/bridge.py sandbox {shlex.quote(path)} 5008 & exec python /code/gateway.py"
        subprocess.run(["podman", "run", "-d", "--name", name,
                        "--network", NETWORK, "--network-alias", "inference", "--network-alias", "superset-mcp",
                        "--userns", "keep-id", "--user", f"{os.getuid()}:{os.getgid()}",
                        "--cap-drop", "all", "--security-opt", "no-new-privileges",
                        "-v", f"{work_dir}:/runtime", "-v", f"{ROOT / 'runner'}:/code:ro",
                        "--entrypoint", "/bin/sh", "docker.io/library/python:3.12-slim-bookworm",
                        "-ec", script], capture_output=True, text=True, check=True, timeout=25)
        gateway.append(name)
        yield probe_file
    finally:
        for name in gateway:
            with stdout.open("ab") as log:
                subprocess.run(["podman", "logs", name], stdout=log, stderr=log, timeout=10)
            subprocess.run(["podman", "rm", "-f", name], capture_output=True, timeout=15)
        bridge.terminate()
        bridge.wait(timeout=8)
        addr.unlink(missing_ok=True)
        probe_file.unlink(missing_ok=True)


def json_file(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def export_session(sandbox_id, folder):
    encoded = folder / "session.tar.gz.b64"
    archive = folder / "session.tar.gz"
    command = ('set -e; bundle=$(mktemp /tmp/studio-session.XXXXXX); trap \'rm -f "$bundle"\' EXIT; '
               'tar -C /job --exclude=./state/xdg_cache_home --exclude=./node_modules '
               '--exclude=./project.tar.gz -czf "$bundle" .; base64 "$bundle"')
    try:
        with encoded.open("wb") as data, (folder / "session-export.log").open("wb") as errors:
            sandbox("exec", sandbox_id, "sh", "-c", command,
                    stdout=data, stderr=errors, check=True, timeout=42)
        with encoded.open("rb") as data, archive.open("wb") as file:
            subprocess.run(["base64", "--decode"], stdin=data, stdout=file,
                           check=True, timeout=10)
        with tarfile.open(archive, "r:gz") as file:
            names = [member.name for member in file if member.isfile()]
        with archive.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        json_file(folder / "session.json", {"sha256": digest, "files": names, "bytes": archive.stat().st_size})
        encoded.unlink()
        return "saved"
    except (OSError, subprocess.SubprocessError, tarfile.TarError) as error:
        return type(error).__name__


def run_attempt(args, agent, prompt, *, nonce=None, probe_file=None, case=None, repeat=1):
    attempt_id = f"{args.mode}-{args.model}-{agent}-{uuid.uuid4().hex[:10]}"
    if nonce:
        attempt_id = "calibration-" + attempt_id
    folder = WORK / "attempts" / attempt_id
    folder.mkdir(mode=0o700, parents=True)
    endpoint = f"http://inference:8080/r/{attempt_id}/v1"
    timeout = min(args.timeout, 120) if nonce else args.timeout
    deadline = min(args.deadline.timestamp(), time.time() + timeout + 45)
    json_file(folder / "settings.json", {"mode": args.mode, "model": args.model, "agent": agent,
                                         "deadline": deadline, "image": args.image,
                                         "task": prompt, "timeout_s": timeout, "protocol": 2,
                                         "case": "calibration" if nonce else "bi",
                                         "reasoning": getattr(args, "reasoning", False), "calibration_nonce": nonce,
                                         "case_id": case.get("case_id") if case else None, "repeat": repeat,
                                         "expected": case.get("expected") if case else None,
                                         "fixture": case.get("fixture") if case else None})
    sandbox_id = None
    status = "environment_error"
    exit_code, detail, session_status = None, None, None
    duration, setup_started, started = None, time.monotonic(), None
    try:
        if nonce:
            # Trusted host relay checks only bytes coming back from the real MCP server.
            # The agent has no mount for this file or the receipt.
            pending = probe_file.with_suffix(".new")
            json_file(pending, {"token": calibration.expected(nonce), "receipt": str(folder / "mcp-receipt.txt")})
            pending.replace(probe_file)
        created = sandbox("create", args.image, capture_output=True, text=True, check=True, timeout=60)
        sandbox_id = created.stdout.strip().splitlines()[-1]
        started = time.monotonic()
        actual_timeout = min(timeout, deadline - time.time())
        if actual_timeout <= 0:
            status = "budget_deadline"
        else:
            with (folder / "stdout.log").open("wb") as out, (folder / "stderr.log").open("wb") as err:
                run = sandbox("exec", sandbox_id, "timeout", "--kill-after=4s", f"{math.ceil(actual_timeout)}s",
                              "python3", "/opt/run_agent.py", agent, endpoint, args.model, prompt,
                              stdout=out, stderr=err, timeout=actual_timeout + 8)
            exit_code = run.returncode
            status = {0: "finished", 124: "timeout"}.get(exit_code, "agent_error")
    except subprocess.TimeoutExpired:
        status = "timeout" if started is not None else "environment_timeout"
    except (OSError, subprocess.CalledProcessError, IndexError) as error:
        detail = str(getattr(error, "stderr", None) or error)
    finally:
        if nonce:
            probe_file.unlink(missing_ok=True)
        if started is not None:
            duration = round(time.monotonic() - started, 3)
        if sandbox_id is not None:
            session_status = export_session(sandbox_id, folder)
            try:
                removed = sandbox("delete", sandbox_id, capture_output=True, text=True, timeout=25)
                if removed.returncode:
                    detail = f"Sandbox deletion returned {removed.returncode}: {removed.stderr.strip()}"
            except (OSError, subprocess.TimeoutExpired) as error:
                detail = f"Sandbox deletion failed: {error}"
        if (folder / "halt.json").is_file():
            status = "repeated_instance_lookup"
        json_file(folder / "execution.json", {"sandbox_id": sandbox_id, "status": status,
                                               "duration_s": duration, "elapsed_with_setup_s": round(time.monotonic() - setup_started, 3),
                                               "returncode": exit_code, "error": detail,
                                               "session_export": session_status})
    if nonce:
        result = {"case": "calibration", "mode": args.mode, "agent": agent, "model": args.model,
                  "status": status, **calibration.evaluate(folder, agent, nonce)}
        result["ready"] = (status == "finished" and result["headless_tools_ok"] and result["tool_returned_probe"]
                           and result["cli_returned_probe"] and session_status == "saved")
        json_file(folder / "calibration.json", result)
    else:
        result = score(folder)
    print(json.dumps({k: v for k, v in result.items() if k not in OBJECT_FIELDS},
                     ensure_ascii=False), flush=True)
    return folder, result


def parse_deadline(value):
    date = datetime.fromisoformat(value)
    if date.tzinfo is None:
        raise ValueError("The deadline needs an explicit timezone")
    return date


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("smoke", "live"))
    parser.add_argument("--model", choices=("gigachat", "qwen"), default="gigachat")
    parser.add_argument("--agents", nargs="+", choices=AGENTS, default=AGENTS)
    parser.add_argument("--image", default=DEFAULT_IMAGE)
    parser.add_argument("--timeout", type=int)
    parser.add_argument("--deadline", type=parse_deadline)
    args = parser.parse_args()
    args.timeout = args.timeout or (90 if args.mode == "smoke" else 720)
    if args.timeout <= 0:
        parser.error("Timeout must be positive")
    if args.mode == "live":
        if args.deadline is None or args.deadline.timestamp() <= time.time():
            parser.error("Live mode requires the rental deadline computed from the current quote")
        check_model(args.model)
    else:
        args.deadline = datetime.fromtimestamp(time.time() + 1800, timezone.utc)
    prompt = (ROOT / "runner" / "task.txt").read_text().strip()
    outputs, failed = [], False
    outcomes = [{"agent": agent, "bi_status": "skipped_deadline"} for agent in args.agents]
    with private_services() as probe_file:
        for outcome in outcomes:
            agent = outcome["agent"]
            if time.time() + min(args.timeout, 120) + args.timeout + 160 > args.deadline.timestamp():
                print("Remaining time is less than one full attempt and cleanup", file=sys.stderr)
                failed = True
                break
            nonce = uuid.uuid4().hex
            probe, check = run_attempt(args, agent, calibration.prompt(nonce), nonce=nonce, probe_file=probe_file)
            outputs.append(str(probe))
            outcome.update(calibration_attempt=probe.name, calibration_passed=check["ready"])
            if not check["ready"]:
                outcome["bi_status"] = "skipped_calibration"
                print(json.dumps(outcome), flush=True)
                failed = True
                continue
            if time.time() + args.timeout + 80 > args.deadline.timestamp():
                failed = True
                break
            folder, result = run_attempt(args, agent, prompt)
            outputs.append(str(folder))
            outcome.update(bi_attempt=folder.name, bi_status=result["status"])
            if result["status"].startswith("environment_") or not (folder / "session.json").exists():
                failed = True
            if args.mode == "smoke" and not (result["status"] == "finished"
                                             and result["mock_mcp_verified"] and result["usage_complete"]
                                             and result["structured_pass"] and (folder / "session.json").exists()):
                failed = True
    name = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:6]
    index = WORK / f"{args.mode}-{name}.json"
    json_file(index, outputs)
    json_file(index.with_suffix(".outcomes.json"), {"protocol": 2, "mode": args.mode,
                                                    "model": args.model, "outcomes": outcomes})
    print(f"Saved attempt index at {index}", flush=True)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
