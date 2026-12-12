"""Build shared CLI overlays and record agent patches for the frozen SWE-rebench sample."""

import argparse
import base64
from contextlib import nullcontext
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import time


ROOT = Path(__file__).resolve().parents[1]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "runner"))

from run import AGENTS, WORK, attempt_name, check_model, export_session, json_file, parse_deadline, private_services, sandbox
from score import final_message, score


PREPARED = ROOT / ".work/swerebench"
IMAGES = PREPARED / "agent-images.json"
AGENT_SOURCE = "localhost/studio-gigachat-bi-agents:local"
OFFICIAL_SECONDS = 3000
LIFETIME_SECONDS = 3300
USAGE_FIELDS = (
    "model_requests", "auxiliary_requests", "length_finishes", "reasoning_only_length_finishes",
    "http_error_responses", "input_tokens_recorded", "output_tokens_recorded",
    "cached_input_tokens_recorded", "requests_with_usage", "usage_complete",
)


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inspect_image(image, runtime="podman"):
    raw = subprocess.check_output([runtime, "image", "inspect", image], text=True, timeout=20)
    return json.loads(raw)[0]


def selected_tasks(selection):
    rows = json.loads(selection.read_text())["selected"]
    if len(rows) != 3 or len({row["instance_id"] for row in rows}) != 3:
        raise ValueError("Expected three frozen task instances")
    for row in rows:
        workdir = Path(row["working_dir"])
        if (not re.fullmatch(r"[A-Za-z0-9_.-]+", row["instance_id"])
                or not re.fullmatch(r"[a-f0-9]{40}", row["base_commit"])
                or "@sha256:" not in row["image"] or not workdir.is_absolute()
                or not re.fullmatch(r"/[A-Za-z0-9_./-]+", row["working_dir"])
                or ".." in workdir.parts or workdir == Path("/")):
            raise ValueError("The selected image, repository path or base commit is invalid")
    return rows


def import_base(task, folder):
    image = task["image"]
    original = inspect_image(image, "docker")
    if not any(ref.endswith(image.split("@", 1)[1]) for ref in original.get("RepoDigests", [])):
        raise ValueError("The Docker image is not the selected digest")
    receipt = folder / "import.json"
    if receipt.exists():
        imported = json.loads(receipt.read_text())
        if imported["official_image"] != image:
            raise ValueError("The imported image receipt belongs to a different official image")
        local = inspect_image(imported["base_image_id"])
        if local.get("RootFS", {}).get("Layers") != original["RootFS"]["Layers"]:
            raise ValueError("The imported root filesystem differs from the official image")
        return local["Id"]
    # Stream the existing local image into rootless Podman instead of fetching
    # another copy from the registry or leaving a multi-gigabyte tar on disk.
    with (folder / "import.log").open("wb") as log:
        producer = subprocess.Popen(["docker", "save", image], stdout=subprocess.PIPE, stderr=log)
        try:
            consumed = subprocess.run(["podman", "load"], stdin=producer.stdout, stdout=log, stderr=log,
                                      timeout=900)
            producer.stdout.close()
            produced = producer.wait(timeout=30)
            if consumed.returncode or produced:
                raise RuntimeError(f"Image import failed for {task['instance_id']}")
        finally:
            if producer.poll() is None:
                producer.terminate()
                producer.wait(timeout=10)
    # Docker's containerd store reports the manifest digest as Id, whereas
    # Podman reports the config digest. Verify unchanged filesystem layers.
    match = re.findall(r"Loaded image(?:\(s\))?: ([^\n]+)", (folder / "import.log").read_text())
    if not match:
        raise ValueError("Podman did not identify the imported base image")
    local = inspect_image(match[-1].strip())
    if local.get("RootFS", {}).get("Layers") != original["RootFS"]["Layers"]:
        raise ValueError("The imported base filesystem differs from the official image")
    for key in ("Env", "Cmd", "WorkingDir", "Entrypoint"):
        if local.get("Config", {}).get(key) != original.get("Config", {}).get(key):
            raise ValueError(f"The imported base configuration differs: {key}")
    json_file(receipt, {"official_image": image, "base_image_id": local["Id"],
                        "layers": original["RootFS"]["Layers"]})
    return local["Id"]


def build_images(selection, output):
    tasks = selected_tasks(selection)
    source = inspect_image(AGENT_SOURCE)
    rows = {}
    for task in tasks:
        directory = output.parent / "overlays" / task["instance_id"]
        directory.mkdir(parents=True, exist_ok=True)
        base_id = import_base(task, directory)
        target = "localhost/studio-swe-" + task["instance_id"].lower() + ":local"
        recipe = overlay_recipe(source["Id"], base_id, task["working_dir"])
        recipe_file = directory / "Containerfile"
        recipe_file.write_text(recipe)
        with (directory / "build.log").open("wb") as log:
            subprocess.run(["podman", "build", "--network=none", "--pull=never", "-t", target,
                            "-f", str(recipe_file), str(directory)], check=True,
                           stdout=log, stderr=log, timeout=900)
        overlay = inspect_image(target)
        tools = verify_tools(target, base_id, task)
        json_file(directory / "tools-check.json", tools)
        rows[task["instance_id"]] = {"image": target, "image_id": overlay["Id"],
                                     "official_image": task["image"], "base_image_id": base_id,
                                     "agent_source_id": source["Id"], "recipe_sha256": digest(recipe_file),
                                     "agents": list(AGENTS), "tools": tools}
        json_file(output, rows)
        print(json.dumps({"instance_id": task["instance_id"], **rows[task["instance_id"]]}), flush=True)
    return rows


def overlay_recipe(source_id, base_id, workdir):
    # Hermes pins its runtime packages to Python >=3.14. Add that interpreter
    # alongside the original 3.13, leaving python/python3 and project venvs intact.
    # OpenCode's native standalone binary avoids four unused architecture builds.
    return (
            f"FROM {source_id} AS agent_tools\n"
            f"FROM {base_id}\n"
            "USER root\n"
            "COPY --from=agent_tools /usr/local/bin/node /usr/local/bin/node\n"
            "COPY --from=agent_tools /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm\n"
            "COPY --from=agent_tools /usr/local/lib/node_modules/@earendil-works/pi-coding-agent /usr/local/lib/node_modules/@earendil-works/pi-coding-agent\n"
            "COPY --from=agent_tools /usr/local/lib/node_modules/@deepseek-ai/dsh /usr/local/lib/node_modules/@deepseek-ai/dsh\n"
            "COPY --from=agent_tools /usr/local/lib/node_modules/@opencode/cli/bin/opencode.exe /usr/local/bin/opencode\n"
            "COPY --from=agent_tools /usr/local/bin/goose /usr/local/bin/goose\n"
            "COPY --from=agent_tools /usr/local/bin/python3.14 /usr/local/bin/python3.14\n"
            "COPY --from=agent_tools /usr/local/lib/libpython3.14.so.1.0 /usr/local/lib/libpython3.14.so.1.0\n"
            "COPY --from=agent_tools /usr/local/lib/python3.14 /usr/local/lib/python3.14\n"
            "COPY --from=agent_tools /opt/hermes /opt/hermes\n"
            "COPY --from=agent_tools /opt/hermes-env /opt/hermes-env\n"
            "COPY --from=agent_tools /usr/bin/rg /usr/bin/rg\n"
            "COPY --from=agent_tools /opt/run_agent.py /opt/run_agent.py\n"
            "RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm "
            "&& ln -s ../lib/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js /usr/local/bin/pi "
            "&& ln -s ../lib/node_modules/@deepseek-ai/dsh/lib/bin.js /usr/local/bin/dsh "
            "&& ln -s /opt/hermes-env/bin/hermes /usr/local/bin/hermes "
            "&& (id analyst >/dev/null 2>&1 || useradd --create-home --non-unique --uid 1000 analyst) "
            f"&& mkdir -p /job /workspace/.cache/uv && chown -R analyst:analyst /job {workdir} /workspace/.cache/uv\n"
            "ENV HOME=/home/analyst UV_CACHE_DIR=/workspace/.cache/uv PIP_CACHE_DIR=/job/tool-cache/pip "
            "PYTHONPYCACHEPREFIX=/job/tool-cache/pycache POETRY_CACHE_DIR=/job/tool-cache/pypoetry\n"
            "WORKDIR /job\n"
            "USER analyst\n"
        )


def verify_tools(image, base_id, task):
    """Probe every installed CLI without network or changing the task repository."""
    identity = ("import hashlib,json,pathlib,sys; p=pathlib.Path(sys.executable).resolve(); "
                "print(json.dumps({'version':sys.version,'path':str(p),"
                "'sha256':hashlib.sha256(p.read_bytes()).hexdigest()}))")
    before = json.loads(subprocess.check_output(
        ["podman", "run", "--rm", "--network=none", base_id, "python3", "-c", identity],
        text=True, timeout=30))
    script = """
import json
import os
from pathlib import Path
import subprocess
import sys

identity, repo, base, agents_json = sys.argv[1:]
runtime = json.loads(subprocess.check_output(['python3', '-c', identity], text=True))
for key in ('XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME', 'XDG_STATE_HOME'):
    os.environ[key] = '/job/tools-check/' + key.lower()
versions = {}
for agent in json.loads(agents_json):
    result = subprocess.run([agent, '--version'], text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, timeout=30)
    if result.returncode:
        raise RuntimeError(f'{agent} version probe failed: {result.stdout}')
    versions[agent] = result.stdout.strip()
utilities = {name: subprocess.check_output([name, '--version'], text=True, stderr=subprocess.STDOUT,
                                         timeout=30).splitlines()[0] for name in ('node', 'npm', 'rg')}
head = subprocess.check_output(['git', '-C', repo, 'rev-parse', 'HEAD'], text=True).strip()
status = subprocess.check_output(['git', '-C', repo, 'status', '--porcelain', '--untracked-files=all'], text=True)
if head != base or status.strip() or Path('/tests/test.sh').exists() or Path('/solution/solve.sh').exists():
    raise RuntimeError('The official task repository or agent/evaluator boundary changed')
print(json.dumps({'python': runtime, 'versions': versions, 'utilities': utilities,
                  'uid': os.getuid(), 'repository_clean': True}))
"""
    checked = json.loads(subprocess.check_output(
        ["podman", "run", "--rm", "--network=none", "--user=analyst", image, "python3", "-c", script,
         identity, task["working_dir"], task["base_commit"], json.dumps(list(AGENTS))],
        text=True, timeout=180))
    if checked["python"] != before or checked["uid"] == 0:
        raise ValueError("The overlay changed the official Python or the probe ran as root")
    return checked


def verify_repository(sandbox_id, task, folder):
    script = """
import json
import os
from pathlib import Path
import platform
import subprocess
import sys

repo, base = sys.argv[1:]
head = subprocess.check_output(['git', '-C', repo, 'rev-parse', 'HEAD'], text=True).strip()
status = subprocess.check_output(['git', '-C', repo, 'status', '--porcelain', '--untracked-files=all'], text=True)
if head != base or status.strip():
    raise RuntimeError('The task repository does not match its clean frozen base commit')
if Path('/tests/test.sh').exists() or Path('/solution/solve.sh').exists():
    raise RuntimeError('Evaluator-only files are present in the agent image')
Path('/job').mkdir(exist_ok=True)
print(json.dumps({'base_commit': head, 'working_dir': repo, 'clean': True,
                  'uid': os.getuid(), 'kernel': platform.release()}))
"""
    result = sandbox("exec", sandbox_id, "python3", "-c", script, task["working_dir"], task["base_commit"],
                     check=True, capture_output=True, text=True, timeout=30)
    (folder / "repository-check.log").write_text(result.stdout + result.stderr)


def export_patch(sandbox_id, task, folder):
    script = """
import base64
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile

repo, base = sys.argv[1:]
subprocess.run(['git', '-C', repo, 'add', '--intent-to-add', '--all'], check=True)
patch = subprocess.check_output(['git', '-C', repo, 'diff', '--binary', '--full-index', base, '--', '.'])
receipt = {'base_commit': base, 'sha256': hashlib.sha256(patch).hexdigest(), 'bytes': len(patch),
           'git_head': subprocess.check_output(['git', '-C', repo, 'rev-parse', 'HEAD'], text=True).strip()}
Path('/job/model.patch').write_bytes(patch)
Path('/job/patch.json').write_text(json.dumps(receipt))
output = io.BytesIO()
with tarfile.open(fileobj=output, mode='w:gz') as bundle:
    for name in ('model.patch', 'patch.json'):
        bundle.add('/job/' + name, arcname=name, recursive=False)
sys.stdout.write(base64.encodebytes(output.getvalue()).decode('ascii'))
"""
    encoded = folder / "patch.tar.gz.b64"
    archive = folder / "patch.tar.gz"
    with encoded.open("wb") as output, (folder / "patch-export.log").open("wb") as errors:
        sandbox("exec", sandbox_id, "python3", "-c", script, task["working_dir"], task["base_commit"],
                stdout=output, stderr=errors, check=True, timeout=70)
    archive.write_bytes(base64.b64decode(b"".join(encoded.read_bytes().split()), validate=True))
    with tarfile.open(archive) as bundle:
        members = bundle.getmembers()
        if len(members) != 2 or {m.name for m in members} != {"model.patch", "patch.json"}:
            raise ValueError("Unexpected files in the exported patch archive")
        if not all(member.isfile() for member in members):
            raise ValueError("Patch archive entries must be regular files")
        patch = bundle.extractfile("model.patch").read()
        receipt = json.load(bundle.extractfile("patch.json"))
    if (receipt["base_commit"] != task["base_commit"] or receipt["bytes"] != len(patch)
            or receipt["sha256"] != hashlib.sha256(patch).hexdigest()):
        raise ValueError("The exported patch failed its checksum verification")
    (folder / "model.patch").write_bytes(patch)
    json_file(folder / "patch.json", receipt)
    encoded.unlink()
    return receipt


def public_instruction(task, path):
    instruction = path.read_text()
    archive = path.parents[2] / "packages" / (task["instance_id"] + ".tar.gz")
    if digest(archive) != task["archive_sha256"]:
        raise ValueError("The frozen task archive failed its checksum verification")
    with tarfile.open(archive) as bundle:
        source = bundle.extractfile("instruction.md").read().decode("utf-8")
    if source != instruction:
        raise ValueError("The public instruction differs from its frozen task package")
    notes = {
        "teng-lin__notebooklm-py-826": "Run existing tests from /notebooklm-py using uv run --offline pytest.",
        "langchain-ai__deepagents-3866": ("Run existing tests from /deepagents/libs/deepagents "
                                         "using uv run --offline --group test pytest."),
        "HKUDS__nanobot-4274": ("Run existing tests from /nanobot using python3 -m pytest. "
                                "Dependencies are installed in system Python; do not create an empty uv environment."),
    }
    prompt = (instruction.rstrip() + "\n\nEnvironment\nDependencies are preinstalled and external network "
              "access is unavailable. " + notes[task["instance_id"]] + "\n")
    return instruction, prompt


def run_task(args, task, overlay, instruction_path, *, services=True):
    """Record a model patch. CPU verification is a subsequent independent operation."""
    agent = getattr(args, "agent", "opencode")
    if agent not in AGENTS:
        raise ValueError(f"Unsupported SWE agent: {agent}")
    attempt_id = attempt_name(args, f"swe-{args.model}-{agent}")
    folder = WORK / "attempts" / attempt_id
    folder.mkdir(mode=0o700, parents=True)
    timeout = OFFICIAL_SECONDS if args.mode == "live" else 90
    deadline = args.deadline.timestamp()
    endpoint = f"http://inference:8080/r/{attempt_id}/v1"
    settings = {
        "case": "swe-rebench", "mode": args.mode, "protocol": 4, "model": args.model, "agent": agent,
        "repeat": 1,
        "instance_id": task["instance_id"], "official_image": task["image"], "image": overlay["image"],
        "image_id": overlay["image_id"], "working_dir": task["working_dir"], "base_commit": task["base_commit"],
        "task_archive_sha256": task["archive_sha256"], "deadline": deadline,
        "official_timeout_s": OFFICIAL_SECONDS, "timeout_s": timeout, "reasoning": args.reasoning == "on",
        "cpus": task["cpus"], "memory_mb": task["memory_mb"], "sandbox_lifetime_s": LIFETIME_SECONDS,
    }
    json_file(folder / "settings.json", settings)
    sandbox_id = None
    status, error = "environment_error", None
    exit_code, duration, patch_status, session_status = None, None, "not_run", None
    setup_started = time.monotonic()
    setup_duration = None
    try:
        instruction, prompt = public_instruction(task, instruction_path)
        settings.update(task=prompt, instruction=instruction, instruction_sha256=digest(instruction_path),
                        prompt_sha256=hashlib.sha256(prompt.encode("utf-8")).hexdigest())
        json_file(folder / "settings.json", settings)
        if time.time() + timeout + 250 > deadline:
            status = "skipped_deadline"
        else:
            if agent not in overlay.get("agents", ["opencode"]):
                raise ValueError(f"The prepared overlay does not contain {agent}")
            if overlay.get("official_image", task["image"]) != task["image"]:
                raise ValueError("The overlay belongs to a different official task image")
            if inspect_image(overlay["image"])["Id"] != overlay["image_id"]:
                raise ValueError("The agent overlay changed after preparation")
            if args.mode == "live":
                check_model(args.model)
            context = private_services(folder) if services else nullcontext()
            with context:
                try:
                    created = sandbox("create", "--lifetime", str(LIFETIME_SECONDS), "--cpu", str(task["cpus"]),
                                      "--memory", "4Gi", "--trial", attempt_id, overlay["image"],
                                      capture_output=True, text=True, check=True, timeout=60)
                    sandbox_id = created.stdout.strip().splitlines()[-1]
                    json_file(folder / "sandbox.json", {"id": sandbox_id})
                    verify_repository(sandbox_id, task, folder)
                    setup_duration = round(time.monotonic() - setup_started, 3)
                    if time.time() + timeout + 150 > deadline:
                        status = "skipped_deadline"
                    else:
                        started = time.monotonic()
                        try:
                            json_file(folder / "agent-start.json", {"time": time.time()})
                            with (folder / "stdout.log").open("wb") as out, (folder / "stderr.log").open("wb") as err:
                                result = sandbox(
                                    "exec", "--timeout-seconds", str(timeout + 30), sandbox_id,
                                    "timeout", "--kill-after=4s", f"{timeout}s", "env", "BI_MCP_ENABLED=0",
                                    f"BI_WORKDIR={task['working_dir']}", "python3", "/opt/run_agent.py",
                                    agent, endpoint, args.model, prompt, stdout=out, stderr=err,
                                    timeout=timeout + 45,
                                )
                            exit_code = result.returncode
                            status = {0: "finished", 124: "timeout", 137: "timeout"}.get(exit_code, "agent_error")
                        except subprocess.TimeoutExpired:
                            status = "timeout"
                        finally:
                            duration = round(time.monotonic() - started, 3)
                finally:
                    if sandbox_id is not None:
                        try:
                            try:
                                export_patch(sandbox_id, task, folder)
                                patch_status = "saved"
                            except (OSError, ValueError, subprocess.SubprocessError, tarfile.TarError) as exc:
                                patch_status = type(exc).__name__
                            session_status = export_session(sandbox_id, folder)
                        finally:
                            try:
                                removed = sandbox("delete", sandbox_id, capture_output=True, text=True, timeout=25)
                                if removed.returncode:
                                    error = f"Sandbox deletion returned {removed.returncode}: {removed.stderr.strip()}"
                            except (OSError, subprocess.SubprocessError) as exc:
                                error = f"Sandbox deletion failed: {exc}"
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as exc:
        detail = str(getattr(exc, "stderr", None) or exc)
        error = detail if error is None else error + "\n" + detail
        if status == "finished":
            status = "execution_error"
    finally:
        json_file(folder / "execution.json", {
            "sandbox_id": sandbox_id, "status": status, "returncode": exit_code, "error": error,
            "duration_s": duration, "setup_duration_s": setup_duration,
            "elapsed_with_setup_s": round(time.monotonic() - setup_started, 3),
            "patch_export": patch_status, "session_export": session_status,
        })
        usage = score(folder, write=False)
        (folder / "final-message.txt").write_text(final_message(folder, agent))
        result = {
            "case": "swe-rebench", "mode": args.mode, "instance_id": task["instance_id"],
            "model": args.model, "agent": agent, "reasoning": args.reasoning == "on", "repeat": 1,
            "status": status, "duration_s": duration,
            "patch_export": patch_status, "session_export": session_status, "evaluation": "pending",
            **{field: usage[field] for field in USAGE_FIELDS},
        }
        json_file(folder / "swe-result.json", result)
        print(json.dumps({"attempt": str(folder), **result}, ensure_ascii=False), flush=True)
    return folder, result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("build-images", "smoke", "live"))
    parser.add_argument("--model", choices=("gigachat", "qwen"), default="gigachat")
    parser.add_argument("--agent", choices=AGENTS, default="opencode")
    parser.add_argument("--instance-id", nargs="+")
    parser.add_argument("--reasoning", choices=("on", "off"), default="on")
    parser.add_argument("--deadline", type=parse_deadline)
    parser.add_argument("--selection", type=Path, default=HERE / "selection.json")
    parser.add_argument("--prepared", type=Path, default=PREPARED)
    parser.add_argument("--images", type=Path, default=IMAGES)
    args = parser.parse_args()
    if args.mode == "build-images":
        build_images(args.selection, args.images)
        return 0
    tasks = selected_tasks(args.selection)
    wanted = set(args.instance_id or [task["instance_id"] for task in tasks])
    if wanted - {task["instance_id"] for task in tasks}:
        parser.error("Only frozen selected tasks may be launched")
    if args.mode == "live" and (args.deadline is None or args.deadline.timestamp() <= time.time()):
        parser.error("Live mode requires the rental's future timezone-aware deadline")
    args.deadline = args.deadline or datetime.fromtimestamp(time.time() + 1800, timezone.utc)
    images = json.loads(args.images.read_text())
    ready = True
    for task in tasks:
        if task["instance_id"] not in wanted:
            continue
        name = task["instance_id"]
        path = args.prepared / "agent-material" / name / "instruction.md"
        _, result = run_task(args, task, images[name], path)
        ready &= result["patch_export"] == "saved" and result["session_export"] == "saved"
        ready &= result["status"] in {"finished", "timeout", "agent_error"}
    return int(not ready)


if __name__ == "__main__":
    sys.exit(main())
