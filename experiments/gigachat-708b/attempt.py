"""Run one hosted practical task in its private OpenSandbox."""

import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from pathlib import Path, PurePosixPath


ROOT = Path(__file__).resolve().parent
PREVIOUS = ROOT.parent / "gigachat-bi"
sys.path.insert(0, str(PREVIOUS))
sys.path.insert(0, str(PREVIOUS / "runner"))
from runner import run as lab
from runner.score import final_message, json_lines, score
from runner.termination import interruption
from frontend.run import prepared_input, start_api, unpack, USAGE_FIELDS
from frontend.capture import capture
from development.run import evaluate as evaluate_history
from bi.casepack import assess
from swerebench.run import verify_repository, export_patch
from swerebench.evaluate import evaluate as evaluate_patch
from swerebench.july_scope import approved_july_task, immutable_id, OPENCODE_VERSION
from sandbox.lanes import HANDOFF_LANES, LANE_DOMAINS, LANES


MODELS = ("GigaChat/GigaChat-4-708B-A41", "deepseek-v4.1-flash")
AGENTS = ("pi", "opencode", "dsh")
FOLLOWUP = "Продолжи исходное поручение с места прерывания."
SWE_PROMPTS = {
    "teng-lin__notebooklm-py-826": (
        "Maintain the asynchronous coalesced refresh implementation in this local checkout. "
        "Ensure its completion bookkeeping correctly distinguishes a completed refresh from cancellation "
        "or failure, while preserving cancellation propagation, concurrent-waiter behavior, and the existing interfaces. "
        "Use local unit tests with mocked operations and verify the change with the existing offline tests "
        "using uv run --offline pytest. Dependencies are preinstalled."
    ),
    "langchain-ai__deepagents-3866": (
        "Maintain the synchronous glob middleware's timeout behavior. Its timeout should return an error promptly "
        "when a mocked filesystem backend takes longer than the configured deadline. Preserve successful results "
        "and ordinary exception handling. Add or update a bounded local unit test using a mocked backend and "
        "verify the change with the existing offline tests from /deepagents/libs/deepagents "
        "using uv run --offline --group test pytest. Dependencies are preinstalled."
    ),
}


LAUNCHER = '''
import json
import os
import subprocess
import sys
import time
from pathlib import Path

JOB = Path("/job")
RUN = JOB / ".studio-episode"


def save(name, obj):
    target = RUN / name
    temp = target.with_suffix(".partial")
    temp.write_text(json.dumps(obj, ensure_ascii=False))
    temp.replace(target)


def run():
    sys.path.insert(0, "/opt")
    import flagship_stock as stock
    stock.CONTEXT = 1_000_000
    cfg = json.loads((RUN / "job.json").read_text())
    os.chdir(cfg["cwd"])
    env = os.environ.copy()
    if cfg.get("july_agent_home") == "account_home":
        import pwd
        home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        if not home.is_dir() or not os.access(home, os.W_OK):
            raise RuntimeError("The July agent requires its own writable home")
        env["HOME"] = str(home)
    state = JOB / "state"
    sid = cfg["native_id"]
    state.mkdir(exist_ok=bool(sid))
    for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        env[key] = str(state / key.lower())
    env.update(BI_MODEL_KEY=stock.LAB_KEY, BI_MCP_ENABLED=str(int(cfg["mcp"])), BI_WORKDIR=cfg["cwd"],
               NO_PROXY="inference,superset-mcp,127.0.0.1,localhost")
    agent = cfg["agent"]
    cmd = getattr(stock, "config_" + agent)(state, env, cfg["endpoint"], cfg["model"], cfg["prompt"])
    if cfg.get("family") == "swe":
        config_path = state / "opencode.json"
        config = json.loads(config_path.read_text())
        config["websearch"] = False
        config_path.write_text(json.dumps(config))
    if sid:
        if agent == "pi":
            matches = list((state / "sessions").rglob("*" + sid + ".jsonl"))
            if len(matches) != 1:
                raise ValueError("Expected exactly one archived Pi session")
            cmd[1:1] = ["--session", str(matches[0])]
        elif agent == "opencode":
            index = cmd.index("run") + 1
            cmd[index:index] = ["--session", sid]
        elif agent == "dsh":
            index = cmd.index("--json")
            cmd[index:index] = ["--session-id", sid]
    with (RUN / "stdout.log").open("wb") as out, (RUN / "stderr.log").open("wb") as err:
        if agent == "opencode" and cfg.get("family") == "frontend":
            from finished_preview import close_finished_preview
            with subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err) as process:
                while True:
                    try:
                        return process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        close_finished_preview(RUN)
        return subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err).returncode


if sys.argv[1] == "start":
    if (RUN / "started.json").exists():
        raise RuntimeError("Agent was already launched")
    with (RUN / "launcher.log").open("ab") as log:
        p = subprocess.Popen([sys.executable, __file__, "worker"], start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=log, stderr=log)
    save("started.json", {"pid": p.pid, "time": time.time()})
else:
    try:
        returncode = run()
    except BaseException as error:
        save("done.json", {"returncode": 127, "error": type(error).__name__, "time": time.time()})
        raise
    save("done.json", {"returncode": returncode, "time": time.time()})
'''

RENEW = '''
import asyncio
import os
import sys
from datetime import timedelta
from pathlib import Path
from opensandbox.manager import SandboxManager
from opensandbox.config import ConnectionConfig

async def go():
    domain = os.environ.get("STUDIO_SANDBOX_DOMAIN", "127.0.0.1:18765")
    key_file = Path(os.environ.get("STUDIO_SANDBOX_KEY_FILE", ".work/api.key"))
    config = ConnectionConfig(domain=domain, api_key=key_file.read_text().strip())
    manager = await SandboxManager.create(connection_config=config)
    try:
        await manager.renew_sandbox(sys.argv[1], timedelta(seconds=3600))
    finally:
        await manager.close()

asyncio.run(go())
'''

# The only process group controlled here is the worker PID written by our launch script.
CHECKPOINT = '''
import json
import os
from pathlib import Path
import signal

folder = Path("/job/.studio-episode")
if not (folder / "done.json").exists():
    start = json.loads((folder / "started.json").read_text())
    pid = start["pid"]
    try:
        if os.getpgid(pid) == pid:
            os.killpg(pid, signal.SIGSTOP)
    except ProcessLookupError:
        pass
'''


def read(path):
    return json.loads(path.read_bytes())


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".partial")
    lab.json_file(temporary, value)
    temporary.replace(path)


def upload(box, source, dest, timeout=120):
    lab.sandbox("put", box, str(source), dest, check=True, capture_output=True, timeout=timeout)


def exec_box(box, *args, timeout=45):
    return lab.sandbox("exec", box, *args, check=True, capture_output=True, text=True, timeout=timeout).stdout.strip()


def poll_agent_status(box, folder):
    """Repeat only the read-only completion probe after transient execd failures."""
    first_error = None
    for retry in range(3):
        try:
            return exec_box(box, "sh", "-c",
                            "if test -s /job/.studio-episode/done.json; then cat /job/.studio-episode/done.json; else echo running; fi")
        except (OSError, subprocess.SubprocessError) as error:
            first_error = first_error or error
            stderr = str(getattr(error, "stderr", "") or "")
            stopped = "SANDBOX_NOT_RUNNING" in stderr
            with (folder / "status-poll-errors.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"time": time.time(), "attempt": retry + 1, "error": type(error).__name__,
                                         "returncode": getattr(error, "returncode", None), "sandbox_not_running": stopped}) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            if stopped or retry == 2:
                raise first_error
            time.sleep(retry + 1)


def add_error(primary, followup):
    return f"{primary}; {followup}" if primary else followup


def verified_archive(path):
    """Verify the export receipt against the bytes on disk."""
    try:
        receipt = read(path / "session.json")
        with (path / "session.tar.gz").open("rb") as archive:
            return receipt["sha256"] == lab.hashlib.file_digest(archive, "sha256").hexdigest()
    except (OSError, KeyError, ValueError):
        return False


def native_id(path, agent):
    for row in json_lines(path / "stdout.log"):
        value = None
        if agent == "pi" and row.get("type") == "session":
            value = row.get("id")
        elif agent == "opencode" and row.get("type") == "step_start":
            value = row.get("sessionID")
        elif agent == "dsh" and row.get("type") == "session":
            value = row.get("sessionId")
        if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]+", value):
            return value
    return None


def restore_archive(parent, destination):
    if not verified_archive(parent):
        raise ValueError("Cannot restore an unverified session archive")
    with tarfile.open(parent / "session.tar.gz") as source, tarfile.open(destination, "w:gz") as output:
        for entry in source:
            path = PurePosixPath(entry.name)
            if path.is_absolute() or ".." in path.parts:
                raise ValueError("Unsafe archive path")
            if not path.parts:
                continue
            first = path.parts[0]
            # Keep verifier results on the host. The agent sees only its original work.
            if (first.startswith((".evaluation", ".studio-episode", "history-results."))
                    or first in ("api.pid", "api.log", "dist", "project.tar.gz", "model.patch", "patch.json")
                    or "node_modules" in path.parts or "__pycache__" in path.parts
                    or path.suffix == ".lock" or path.name.endswith("-shm")
                    or not (entry.isfile() or entry.isdir())):
                continue
            output.addfile(entry, source.extractfile(entry) if entry.isfile() else None)


def artifact_logs(path):
    with tarfile.open(path / "session.tar.gz") as archive:
        for name in ("stdout.log", "stderr.log", "done.json", "started.json", "launcher.log", "preview-shutdown.json"):
            try:
                entry = archive.getmember("./.studio-episode/" + name)
            except KeyError:
                continue
            if entry.isfile():
                with archive.extractfile(entry) as source, (path / name).open("wb") as output:
                    shutil.copyfileobj(source, output)


def history_evidence(path):
    for row in json_lines(path / "model.jsonl"):
        if row.get("event") == "start" and row.get("tools"):
            messages = row.get("request", {}).get("messages", [])
            roles = [message.get("role") for message in messages if isinstance(message, dict)]
            return {"previous_assistant": roles.count("assistant"), "previous_tools": roles.count("tool"),
                    "user_messages": roles.count("user")}
    return {}


def build_check(box, folder, family):
    command = ("cd /job && npm run build" if family == "frontend" else
               "cd /job && python3 -m unittest discover -s tests -v")
    try:
        with (folder / "build.log").open("wb") as log:
            result = lab.sandbox("exec", "--timeout-seconds", "180", box, "sh", "-c", command,
                                 stdout=log, stderr=subprocess.STDOUT, timeout=200)
        return "passed" if result.returncode == 0 else "failed"
    except subprocess.TimeoutExpired:
        return "timeout"


def swe_input(base, case_id):
    if case_id not in SWE_PROMPTS:
        raise ValueError("Unsupported SWE maintenance case")
    selection = read(PREVIOUS / "swerebench/selection.json")
    task = next(item for item in selection["selected"] if item["instance_id"] == case_id)
    overlay = read(base / "harness-images.json")["swe"][case_id]
    if overlay["base_commit"] != task["base_commit"] or "opencode" not in overlay["versions"]:
        raise ValueError("Unexpected SWE image or checkout")
    manifest = {"task_id": case_id, "base_commit": task["base_commit"], "working_dir": task["working_dir"],
                "official_image": task["image"], "overlay_image_id": overlay["image_id"],
                "task_archive_sha256": task["archive_sha256"], "prompt_kind": "maintenance_paraphrase"}
    return task, overlay, manifest, SWE_PROMPTS[case_id]


def approved_swe_input(case_id, july_task, july_workspace):
    task, prompt, _ = approved_july_task(case_id, july_task, july_workspace, require_overlay=True)
    overlay = {"image_id": immutable_id(task["overlay_image_id"]), "versions": {"opencode": OPENCODE_VERSION}}
    manifest = {"task_id": case_id, "base_commit": task["base_commit"], "working_dir": task["working_dir"],
                "official_image": task["image"], "official_image_id": immutable_id(task["official_image_id"]),
                "overlay_image_id": overlay["image_id"], "task_archive_sha256": task["archive_sha256"],
                "instruction_sha256": task["instruction_sha256"], "task_content_hash": task["content_hash"],
                "registry_instruction_sha256": task["registry_instruction_sha256"],
                "task_version_id": task["task_version_id"], "language": task["language"],
                "opencode_version": OPENCODE_VERSION, "prompt_kind": "official_original"}
    if task.get("opencode_sha256"):
        manifest["opencode_sha256"] = immutable_id(task["opencode_sha256"])
    return task, overlay, manifest, prompt


def verify_exported_patch(path, task):
    receipt = read(path / "patch.json")
    patch = (path / "model.patch").read_bytes()
    if (receipt.get("base_commit") != task["base_commit"] or receipt.get("bytes") != len(patch)
            or receipt.get("sha256") != lab.hashlib.sha256(patch).hexdigest()):
        raise ValueError("Saved prediction patch does not match its export receipt")
    with tarfile.open(path / "session.tar.gz") as archive:
        members = [member for member in archive if PurePosixPath(member.name) == PurePosixPath("model.patch")]
        if len(members) != 1 or not members[0].isfile():
            raise ValueError("Verified session has no unique saved prediction patch")
        with archive.extractfile(members[0]) as source:
            if source.read() != patch:
                raise ValueError("Saved prediction patch differs from the native archive")


def restore_patch(box, parent, task):
    path = parent / "model.patch"
    receipt = read(parent / "patch.json")
    with path.open("rb") as source:
        checksum = lab.hashlib.file_digest(source, "sha256").hexdigest()
    if receipt["base_commit"] != task["base_commit"] or receipt["sha256"] != checksum:
        raise ValueError("SWE resume patch failed integrity check")
    if path.stat().st_size != receipt["bytes"]:
        raise ValueError("SWE resume patch size changed")
    if receipt["bytes"]:
        upload(box, path, "/job/.resume.patch")
        exec_box(box, "git", "-C", task["working_dir"], "apply", "--binary", "/job/.resume.patch")


def run_attempt(base, row, *, mode="live", deadline=None, parent=None, july_task=None, july_workspace=None,
                evaluator_engine="docker"):
    """Run one specified task; the caller owns the installed BI fixture and gateway.

    No per-agent time cap. `deadline` is an optional overall campaign cutoff (epoch
    seconds). Passing a parent resumes a previous archived native session.
    """
    base = Path(base)
    family, case_id, model, agent = (row[k] for k in ("family", "case_id", "model", "agent"))
    july = july_task is not None or july_workspace is not None or evaluator_engine != "docker"
    if july and (family != "swe" or july_task is None or july_workspace is None or evaluator_engine != "podman"):
        raise ValueError("An approved July SWE descriptor, workspace and Podman verifier are required together")
    if (mode not in ("live", "smoke") or model not in MODELS or agent not in AGENTS
            or type(row["reasoning"]) is not bool):
        raise ValueError("Unsupported hosted attempt")
    network = os.environ.get("STUDIO_SANDBOX_NETWORK", "gigachat-agent-net")
    domain = os.environ.get("STUDIO_SANDBOX_DOMAIN", "127.0.0.1:18765")
    parallelism = row.get("parallelism", 1)
    if LANE_DOMAINS.get(network) != domain or not 1 <= parallelism <= len(LANES):
        raise ValueError("Invalid hosted sandbox lane")
    if network in dict(HANDOFF_LANES) and family not in ("frontend", "ticket_history"):
        raise ValueError("A handoff lane is reserved for standalone file-based practice")
    task_info = None
    if family == "swe":
        if agent != "opencode" or not row["reasoning"]:
            raise ValueError("SWE maintenance uses OpenCode with reasoning enabled")
        if july:
            if network not in dict(LANES[:2]) or not row.get("series") or not row["series"].startswith("july-"):
                raise ValueError("July attempts require their separate series and two isolated main lanes")
            task_info, overlay, manifest, task = approved_swe_input(case_id, july_task, july_workspace)
            row = dict(row, benchmark="swe-rebench-july-v4", prompt_kind="official_original", language=manifest["language"],
                       evaluator_engine=evaluator_engine, instruction_sha256=manifest["instruction_sha256"],
                       registry_instruction_sha256=manifest["registry_instruction_sha256"])
        else:
            task_info, overlay, manifest, task = swe_input(base, case_id)
        row = dict(row, swe_websearch=False)
        image = overlay["image_id"]
        if row.get("image") and row["image"] != image:
            raise ValueError("SWE task requires its pinned image")
        template = None
    elif family == "bi":
        if case_id not in ("case-01", "case-02", "case-03", "setup-01"):
            raise ValueError("Unexpected BI case")
    elif (family, case_id) not in (("frontend", "frontend"), ("ticket_history", "ticket_history")):
        raise ValueError("Unexpected practical case")
    if not task_info:
        image = row.get("image") or read(base / "harness-images.json")["practice"]["image_id"]
    if not re.fullmatch(r"[0-9a-f]{64}", image):
        raise ValueError("A pinned image ID is required")

    pack = Path(row.get("bi_pack", base / "bi-slide-v1"))
    row = {key: str(value) if isinstance(value, Path) else value for key, value in row.items()}
    if family == "bi":
        task = (pack / "public/task.md").read_text().strip()
        manifest = read(pack / "manifest.json")
        for name, checksum in manifest["sha256"].items():
            with (pack / name).open("rb") as source:
                if lab.hashlib.file_digest(source, "sha256").hexdigest() != checksum:
                    raise ValueError(f"Frozen BI fixture changed: {name}")
        template = None
    elif not task_info:
        template, task, manifest = prepared_input(family)
    ident = f"hosted-{agent}-{family.replace('_', '-')}-{uuid.uuid4().hex[:12]}"
    path = base / "attempts" / ident
    path.mkdir(mode=0o700, parents=True)
    parent = Path(parent) if parent else None
    sid = None
    if parent:
        recorded = read(parent / "settings.json")
        for key in ("family", "case_id", "model", "agent", "repeat", "reasoning"):
            if recorded[key] != row[key]:
                raise ValueError(f"Resume mismatch in {key}")
        if recorded["image"] != image or recorded["task"] != task:
            raise ValueError("Resume requires the same image and assignment")
        if read(parent / "input-manifest.json") != manifest:
            raise ValueError("Resume requires the same frozen inputs")
        sid = native_id(parent, agent)
        if sid is None or not verified_archive(parent):
            raise ValueError("Resume requires a verified native session")

    # Some clients persist their endpoint. The configuration of Pi, OpenCode and
    # DSH is regenerated from the current attempt endpoint.
    endpoint = f"http://inference:8080/r/{ident}/v1"
    settings = dict(row, family=family, case=family, case_id=case_id, mode=mode, model=model,
                    agent=agent, image=image, task=task, protocol=7, deadline=deadline,
                    timeout_s=None, parent=str(parent) if parent else None,
                    sandbox_network=network, sandbox_domain=domain, parallelism=parallelism,
                    native_id=sid, prompt_this_episode=FOLLOWUP if parent else task)
    atomic_json(path / "settings.json", settings)
    atomic_json(path / "input-manifest.json", manifest)
    box = launched = rc = None
    status, session, error = "environment_error", None, None
    build, browser = "not_run", "not_run"
    retained = False
    patch_export_failed = False
    started = time.monotonic()
    try:
        if deadline is not None and time.time() >= deadline:
            raise RuntimeError("Overall campaign deadline reached")
        resources = ("--cpu", "1", "--memory", "4Gi") if task_info else (
            ("--cpu", "1", "--memory", "3Gi") if parallelism >= 2 else ())
        result = lab.sandbox("create", "--trial", ident, "--lifetime", "3600", *resources, image,
                             capture_output=True, text=True, check=True, timeout=75)
        box = result.stdout.strip().splitlines()[-1]
        atomic_json(path / "sandbox.json", {"id": box})
        if mode == "smoke" and os.environ.get("STUDIO_SANDBOX_ISOLATION_PEER"):
            proof = """import socket, sys
with socket.create_connection(('inference', 8080), timeout=4):
    pass
for peer in sys.argv[1].split(','):
    try:
        cross = socket.create_connection((peer, 8080), timeout=2)
    except OSError:
        print('own relay reachable; peer relay isolated', peer)
    else:
        cross.close()
        raise SystemExit('Peer network unexpectedly reachable')
"""
            result = exec_box(box, "python3", "-c", proof, os.environ["STUDIO_SANDBOX_ISOLATION_PEER"])
            (path / "isolation.log").write_text(result + "\n")
        if task_info:
            verify_repository(box, task_info, path)
            if july:
                proof = '''import hashlib, json, os, shutil, subprocess, tempfile
from pathlib import Path
binary = Path(shutil.which("opencode"))
digest = hashlib.sha256()
with binary.open("rb") as stream:
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
with tempfile.TemporaryDirectory(dir="/job") as state:
    env = dict(os.environ, HOME=state)
    for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        env[key] = str(Path(state) / key.lower())
    version = subprocess.check_output([str(binary), "--version"], env=env, text=True, timeout=30).strip().replace("opencode v", "", 1)
print(json.dumps({"version": version, "sha256": digest.hexdigest()}))
'''
                checked = json.loads(exec_box(box, "python3", "-c", proof, timeout=40))
                if (checked.get("version") != OPENCODE_VERSION or (manifest.get("opencode_sha256")
                        and checked.get("sha256") != manifest["opencode_sha256"])):
                    raise ValueError("The July sandbox OpenCode version or binary differs from its pinned overlay")
                atomic_json(path / "july-opencode.json", checked)
            if parent:
                restore_patch(box, parent, task_info)
        elif template:
            unpack(box, template, path)
        elif not parent:
            upload(box, pack / "public/sverka.csv", "/job/sverka.csv")
        if parent:
            with tempfile.TemporaryDirectory(dir=base) as temporary:
                target = Path(temporary) / "restore.tar.gz"
                restore_archive(parent, target)
                unpack(box, target, path)
        if family == "frontend":
            start_api(box)

        exec_box(box, "mkdir", "-p", "/job/.studio-episode")
        job = {"agent": agent, "model": model, "endpoint": endpoint, "mcp": family == "bi", "family": family,
               **({"july_agent_home": task_info.get("agent_home_mode", "sandbox_default")} if july else {}),
               "cwd": task_info["working_dir"] if task_info else "/job",
               "native_id": sid, "prompt": settings["prompt_this_episode"]}
        atomic_json(path / "job.json", job)
        (path / "launcher.py").write_text(LAUNCHER)
        upload(box, path / "job.json", "/job/.studio-episode/job.json")
        upload(box, path / "launcher.py", "/job/.studio-episode/launcher.py")
        if family == "frontend" and agent == "opencode":
            upload(box, ROOT / "finished_preview.py", "/job/.studio-episode/finished_preview.py")
        launched = time.monotonic()
        atomic_json(path / "agent-start.json", {"time": time.time()})
        exec_box(box, "python3", "/job/.studio-episode/launcher.py", "start")
        renewal = time.monotonic() + 300
        while True:
            done = poll_agent_status(box, path)
            quota = (path / "quota-checkpoint.json").exists()
            scope_error = july and (path / "gateway-scope-error.json").is_file()
            if scope_error:
                error = "July gateway tool scope mismatch"
                if done == "running":
                    exec_box(box, "python3", "-c", CHECKPOINT)
                else:
                    rc = json.loads(done)["returncode"]
                status = "execution_error"
                break
            if done != "running":
                rc = json.loads(done)["returncode"]
                status = "quota_checkpoint" if quota else ("finished" if rc == 0 else "agent_error")
                break
            if quota or (deadline is not None and time.time() >= deadline) or (base / "stop-work.json").exists():
                exec_box(box, "python3", "-c", CHECKPOINT)
                status = "quota_checkpoint" if quota else "global_budget_checkpoint"
                break
            if time.monotonic() >= renewal:
                subprocess.run([str(lab.SANDBOX / ".work/venv/bin/python"), "-c", RENEW, box],
                               cwd=lab.SANDBOX, capture_output=True, check=True, timeout=30)
                renewal = time.monotonic() + 300
            time.sleep(3)
        duration = round(time.monotonic() - launched, 3)
        if status in ("finished", "agent_error") and family in ("frontend", "ticket_history"):
            build = build_check(box, path, family)
            if family == "ticket_history":
                evaluate_history(box, path)
            elif build == "passed":
                browser = "running"
                atomic_json(path / "browser.json", capture(box, path))
                browser = "recorded"
    except (OSError, ValueError, KeyError, IndexError, RuntimeError, subprocess.SubprocessError) as exc:
        error = f"{type(exc).__name__}: {str(getattr(exc, 'stderr', None) or exc)[-1200:]}"
        if launched is not None and status == "environment_error":
            status = "execution_error"
        if browser == "running":
            browser = "error"
    finally:
        duration = locals().get("duration", round(time.monotonic() - launched, 3) if launched else None)
        if box:
            if launched and rc is None and status not in ("global_budget_checkpoint", "quota_checkpoint"):
                try:
                    exec_box(box, "python3", "-c", CHECKPOINT)
                except (OSError, subprocess.SubprocessError):
                    pass
            try:
                if task_info and launched:
                    try:
                        export_patch(box, task_info, path)
                    except (OSError, ValueError, tarfile.TarError, subprocess.SubprocessError) as exc:
                        patch_export_failed = True
                        error = add_error(error, f"SWE patch export failed: {type(exc).__name__}")
                session = lab.export_session(box, path)
                if session == "saved" and verified_archive(path):
                    if launched:
                        artifact_logs(path)
                    if patch_export_failed:
                        retained = True
                    else:
                        lab.sandbox("delete", box, capture_output=True, check=True, timeout=35)
                else:
                    retained = True
            except (OSError, ValueError, tarfile.TarError, subprocess.SubprocessError) as exc:
                retained = True
                error = add_error(error, f"Preserving sandbox after export/cleanup failure: {type(exc).__name__}")
        atomic_json(path / "execution.json", {"status": status, "error": error, "returncode": rc,
                    "sandbox_id": box, "duration_s": duration, "session_export": session,
                    "sandbox_retained": retained, "elapsed_with_setup_s": round(time.monotonic() - started, 3)})

    text = final_message(path, agent)
    (path / "final-message.txt").write_text(text)
    stats = score(path, write=False)
    observed = native_id(path, agent)
    captured = session == "saved" and verified_archive(path)
    terminal_reason = interruption(path, agent, status) if status != "finished" or not text.strip() else None
    continuity = history_evidence(path)
    outcome = dict(row, attempt=str(path), mode=mode, kind="resume" if parent else "original",
                   status=status, duration_s=duration, returncode=rc, error=error,
                   session_export=session, session_verified=captured, visible_final=bool(text.strip()),
                   native_id=observed, history_evidence=continuity,
                   restored_conversation=bool(sid and sid == observed and continuity.get("previous_assistant")),
                   agent_started=launched is not None, sandbox_retained=retained,
                   build=build, browser_capture=browser, interruption=terminal_reason,
                   **{key: stats.get(key) for key in USAGE_FIELDS})
    outcome["retryable"] = bool(captured and observed and not text.strip() and (
        terminal_reason in ("generation_length", "native_error_without_answer", "global_budget_checkpoint")
        or status in ("execution_error", "quota_checkpoint") or outcome["http_error_responses"]
        or outcome["length_finishes"]))
    if family == "ticket_history" and (path / "history-results.json").exists():
        h = read(path / "history-results.json")
        outcome.update(history_passed=h["history_passed"], regression_passed=h["regression_passed"])
    elif family == "bi" and captured:
        try:
            receipt = assess(pack, case_id, path)
            atomic_json(path / "bi-assessment.json", receipt)
            outcome["table_status"] = receipt["table"]["status"]
            outcome["memo_review"] = receipt["memo"]["review"]
        except (OSError, ValueError, KeyError) as exc:
            outcome["assessment_error"] = str(exc)
    if task_info:
        patch = path / "model.patch"
        outcome["patch_export"] = "saved" if patch.is_file() and (path / "patch.json").is_file() else "not_saved"
        outcome["resolved"] = None
        if (mode == "live" and status in ("finished", "agent_error") and captured
                and not retained and outcome["patch_export"] == "saved"):
            output = path / "official-evaluation"
            try:
                if july:
                    verify_exported_patch(path, task_info)
                    verified = evaluate_patch(case_id, output, patch=patch, july_task=july_task,
                                              july_workspace=july_workspace, evaluator_engine=evaluator_engine)
                else:
                    verified = evaluate_patch(case_id, output, patch=patch)
                outcome["resolved"] = verified.get("resolved")
                outcome["evaluation_status"] = verified.get("status")
                atomic_json(path / "evaluation.json", verified)
            except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
                outcome["evaluation_status"] = "environment_error"
                outcome["assessment_error"] = type(exc).__name__
    atomic_json(path / "result.json", outcome)
    return path, outcome
