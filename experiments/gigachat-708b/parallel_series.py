"""Resume the hosted comparison with one isolated OpenSandbox network per model."""

import argparse
from collections import Counter, deque
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import contextmanager, ExitStack
import fcntl
import http.client
import itertools
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler

import run_series as series
from sandbox.lanes import LANES, HANDOFF_LANES


ROOT, WORK, PREVIOUS = series.ROOT, series.WORK, series.PREVIOUS
SANDBOX = PREVIOUS / "sandbox"


def podman(*args, **kwargs):
    return subprocess.run(["podman", *args], check=True, timeout=30, **kwargs)


def quiet_health(port, child):
    opener = build_opener(ProxyHandler({}))
    url = f"http://127.0.0.1:{port}/health"
    for _ in range(60):
        if child.poll() is not None:
            raise RuntimeError(f"OpenSandbox server on {port} stopped")
        try:
            with opener.open(url, timeout=0.7) as reply:
                if reply.status == 200:
                    return
        except OSError:
            time.sleep(0.25)
    raise TimeoutError(f"OpenSandbox server on {port} did not reach health")


def empty_lanes(channels=LANES):
    env = dict(os.environ, CONTAINERS_CONF_OVERRIDE=str(SANDBOX / ".work/podman.conf"))
    for network, _ in channels:
        active = podman("ps", "--filter", f"network={network}", "--filter", "name=sandbox-",
                        "--format", "{{.Names}}", capture_output=True, text=True, env=env).stdout.strip()
        if active:
            raise RuntimeError(f"Agent sandboxes still active in {network}: {active}")


@contextmanager
def isolated_services(run, secret, offline, *, channels=LANES, with_mcp=True, cloud_interval=5):
    if (channels, with_mcp) not in ((LANES, True), (LANES[:4], True), (LANES[:2], True),
                                    (HANDOFF_LANES, False), (LANES[:2], False)):
        raise ValueError("Unsupported hosted service layout")
    relay = PREVIOUS / "runner/bridge.py"
    sandbox_work = SANDBOX / ".work"
    existing = podman("network", "ls", "--format", "{{.Name}}", capture_output=True, text=True).stdout.splitlines()
    for network, _ in channels:
        if network not in existing:
            podman("network", "create", "--internal", "--opt", "isolate=true", network,
                   stdout=subprocess.DEVNULL)
    empty_lanes(channels)
    # Host-only directory holds API credentials for the sandbox servers. The
    # separate mounted directory contains only Unix sockets for model/MCP IO.
    with tempfile.TemporaryDirectory(prefix="studio-pairs-") as temp, ExitStack() as cleanup:
        private = Path(temp)
        sockets = private / "relay"
        sockets.mkdir(mode=0o700)
        log = cleanup.enter_context((run / "parallel-relay.log").open("ab"))
        start = [sys.executable, str(ROOT / "hosted_gateway.py"), "--work", str(WORK),
                 "--socket", str(sockets / "model.sock")]
        start += ["--offline"] if offline else ["--credentials", str(secret)]
        if not offline:
            start += ["--cloud-streams", "1", "--cloud-min-interval", str(cloud_interval)]
        model = subprocess.Popen(start, stdout=log, stderr=log)
        cleanup.callback(series.terminate, model)
        if with_mcp:
            mcp = subprocess.Popen([sys.executable, str(relay), "host", str(sockets / "mcp.sock"), "15008"],
                                   stdout=log, stderr=log)
            cleanup.callback(series.terminate, mcp)
            series.ready(sockets / "mcp.sock", mcp)
        series.ready(sockets / "model.sock", model)
        podman_socket = Path(os.environ["XDG_RUNTIME_DIR"]) / "gigachat-agent-podman.sock"
        if not podman_socket.is_socket():
            raise RuntimeError("The pinned OpenSandbox Podman service must be active")
        base = (sandbox_work / "server.toml").read_text()
        settings, addresses = [], []
        for index, (network, port) in enumerate(channels, start=1):
            config = private / f"lane-{index}.toml"
            replacements = {"port = 18765": f"port = {port}",
                            'network_mode = "gigachat-agent-net"': f'network_mode = "{network}"',
                            str(sandbox_work / "sandboxes.sqlite"): str(private / f"lane-{index}.sqlite")}
            text = base
            for old, new in replacements.items():
                if text.count(old) != 1:
                    raise ValueError(f"Unexpected base server setting: {old}")
                text = text.replace(old, new)
            with os.fdopen(os.open(config, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as file:
                file.write(text)
            command = [str(sandbox_work / "venv/bin/opensandbox-server"), "--config", str(config)]
            env = dict(os.environ, DOCKER_HOST="unix://" + str(podman_socket))
            server = subprocess.Popen(command, stdout=log, stderr=log, env=env)
            cleanup.callback(series.terminate, server)
            quiet_health(port, server)
            name = f"gigachat-hosted-pair-{index}-{os.getpid()}"
            script = "exec python /bridge.py sandbox /relays/model.sock 8080"
            aliases = ["--network-alias", "inference"]
            if with_mcp:
                script = "python /bridge.py sandbox /relays/mcp.sock 5008 & " + script
                aliases += ["--network-alias", "superset-mcp"]
            podman("run", "-d", "--pull=never", "--http-proxy=false", "--name", name,
                   "--network", network, *aliases,
                   "--userns", "keep-id", "--user", f"{os.getuid()}:{os.getgid()}",
                   "--cap-drop", "all", "--security-opt", "no-new-privileges",
                   "-v", f"{sockets}:/relays:ro", "-v", f"{relay}:/bridge.py:ro",
                   "--entrypoint", "/bin/sh", "docker.io/library/python:3.12-slim-bookworm",
                   "-ec", script, stdout=log, stderr=log)
            cleanup.callback(podman, "rm", "-f", "--time", "0", name, stdout=log, stderr=log)
            details = json.loads(podman("inspect", name, capture_output=True, text=True).stdout)[0]
            addresses.append(details["NetworkSettings"]["Networks"][network]["IPAddress"])
            settings.append({"STUDIO_SANDBOX_NETWORK": network, "STUDIO_SANDBOX_DOMAIN": f"127.0.0.1:{port}",
                             "STUDIO_SANDBOX_KEY_FILE": str(sandbox_work / "api.key")})
        if offline:
            for index, env in enumerate(settings):
                env["STUDIO_SANDBOX_ISOLATION_PEER"] = ",".join(ip for j, ip in enumerate(addresses) if j != index)
        if channels == HANDOFF_LANES:
            yield {series.MODELS[0]: settings[1::2], series.MODELS[1]: settings[::2]}
        else:
            yield {model: settings[index::len(series.MODELS)] for index, model in enumerate(series.MODELS)}


def worker(row, parent, mode, env):
    os.environ.update(env)
    return series.run_attempt(WORK, row, mode=mode, parent=parent)


def interleave(groups):
    queues = [deque(group) for group in groups if group]
    while queues:
        for queue in queues:
            yield queue.popleft()
        queues = [queue for queue in queues if queue]


def alternate_agents(rows, offset=0):
    agents = {}
    for row in rows:
        agents.setdefault(row["agent"], []).append(row)
    order = list(agents.values())
    return list(interleave(order[offset:] + order[:offset]))


def swe_waves(rows):
    eligible, excluded = {}, []
    for row in rows:
        if row["case_id"] not in series.SWE_PROMPTS:
            excluded.append(row)
            continue
        pair = eligible.setdefault(row["case_id"], {})
        if row["model"] in pair or row["agent"] != "opencode" or row["reasoning"] is not True or row["repeat"] != 1:
            raise ValueError("Unexpected condition in the frozen SWE matrix")
        pair[row["model"]] = row
    if excluded:
        # The caller records these dispositions without submitting them.
        yield excluded
    if not eligible:
        return
    if set(eligible) != set(series.SWE_PROMPTS) or len(eligible) != 2 or any(set(pair) != set(series.MODELS) for pair in eligible.values()):
        raise ValueError("Expected the two authorized SWE tasks for both models")
    selection = json.loads((PREVIOUS / "swerebench/selection.json").read_bytes())["selected"]
    directories = {task["instance_id"]: task["working_dir"] for task in selection if task["instance_id"] in eligible}
    if set(directories) != set(eligible) or len(set(directories.values())) != 2 or not all(directories.values()):
        raise ValueError("Concurrent SWE tasks require distinct working directories")
    model_a, model_b = series.MODELS
    task_a, task_b = eligible.values()
    yield [task_a[model_a], task_b[model_b]]
    yield [task_b[model_a], task_a[model_b]]


def bundles(rows):
    """Earlier BI snapshots have a barrier; the final one can overlap independent projects."""
    bi = (row for row in rows if row["family"] == "bi")
    snapshots = [list(case) for _, case in itertools.groupby(bi, key=lambda row: row["case_id"])]
    for case in snapshots[:-1]:
        yield alternate_agents(case)
    independent = {}
    for row in rows:
        if row["family"] not in ("bi", "swe"):
            independent.setdefault(row["family"], []).append(row)
    practical = ([snapshots[-1]] if snapshots else []) + list(independent.values())
    if practical:
        # Alternate families and offset their shell order identically for both models.
        # Each model still has a FIFO and all conditions keep their frozen identities.
        yield list(interleave(alternate_agents(group, index) for index, group in enumerate(practical)))
    yield from swe_waves(row for row in rows if row["family"] == "swe")


def rerun_reason(row):
    """Use execution evidence only. A model's answer and its test score are never retry criteria."""
    status = row.get("status")
    if row.get("family") == "swe" and row.get("attempt") and row.get("swe_websearch") is not False:
        return "superseded SWE configuration: interactive search was advertised in an offline repository task"
    if row.get("kind") == "resume" or row.get("parent") or row.get("restored_conversation"):
        return "prior technical continuation"
    if status in ("environment_error", "execution_error", "quota_checkpoint", "global_budget_checkpoint"):
        return status
    if row.get("interruption") in ("native_error_without_answer", "generation_length"):
        return row["interruption"]
    if (row.get("agent") == "dsh" and row.get("attempt") and row.get("native_id")
            and row.get("session_verified") and not row.get("visible_final")):
        # This DSH version can exit zero after its native store fails mid-tool-call.
        # Check the session-specific stderr before classifying a missing final as technical.
        error_log = Path(row["attempt"]) / "stderr.log"
        message = f'dsh: session "{row["native_id"]}": flush on a closed handle'
        if error_log.is_file() and message in error_log.read_text(errors="replace").splitlines():
            return "native session write failed before the final answer"
    if row.get("agent_started") and not row.get("session_verified"):
        return "unverified native archive"
    if row.get("http_error_responses"):
        return "model API request failure"
    if row.get("attempt"):
        trace = Path(row["attempt"]) / "model.jsonl"
        if trace.is_file():
            with trace.open() as stream:
                for event in map(json.loads, stream):
                    if event.get("event") != "finish":
                        continue
                    if event.get("error"):
                        return "model transport error"
                    if ("null" in (event.get("finish_reasons") or {}).values()
                            and not event.get("content") and not event.get("tool_call_frames")):
                        return "provider returned an empty invalid finish"
    if row.get("browser_capture") == "error" or row.get("evaluation_status") == "environment_error":
        return "evaluation infrastructure error"
    if row.get("assessment_error") or row.get("error"):
        return "recorded execution or assessment error"
    return None


def lane_envs(lanes):
    """Normalize the original single-slot mapping and the expanded lane mapping."""
    return {model: [env] if isinstance(env, dict) else list(env) for model, env in lanes.items()}


def unfinished_practice(rows, progress, modes):
    remaining = []
    for row in rows:
        if row["family"] == "swe" or row["reasoning"] not in modes:
            continue
        prior = progress.get(series.key(row))
        if not prior:
            remaining.append(dict(row, reason="unstarted"))
            continue
        last = prior[-1]
        reason = rerun_reason(last)
        if reason or not (last.get("status") == "finished" and last.get("visible_final") and last.get("session_verified")):
            remaining.append(dict(row, reason=reason or "no verified final"))
    return remaining


def deferred_conditions(run):
    events = run / "scheduler-events.jsonl"
    if not events.is_file():
        return set()
    with events.open(encoding="utf-8") as source:
        return {event["attempt"] for event in map(json.loads, source)
                if event.get("event") == "provider_retry" and event.get("state") == "deferred"}


SWE_PAIR_MIN_MEMORY = 17 * 1024**3 // 2
PODMAN_UNIT = "gigachat-agent-podman.service"


def swe_memory_limit():
    """Return the Podman service cgroup limit when available."""
    try:
        response = subprocess.run(["systemctl", "--user", "show", PODMAN_UNIT, "--value", "-p", "ControlGroup"],
                                  capture_output=True, text=True, timeout=10, check=True)
        group = Path(response.stdout.strip())
        if not group.is_absolute() or group.name != PODMAN_UNIT or ".." in group.parts:
            return None
        return (Path("/sys/fs/cgroup") / group.relative_to("/") / "memory.max").read_text().strip()
    except (OSError, subprocess.SubprocessError):
        return None


def swe_policy(run):
    limit = swe_memory_limit()
    limit_bytes = int(limit) if limit and limit.isdecimal() else None
    width = 1 if limit_bytes is not None and limit_bytes < SWE_PAIR_MIN_MEMORY else 2
    series.atomic_json(run / "swe-policy.json", {"time": time.time(), "unit": PODMAN_UNIT, "memory_max": limit,
                                               "pair_min_memory_bytes": SWE_PAIR_MIN_MEMORY, "parallel_swe": width,
                                               "reason": "service_memory_limit" if width == 1 else "separate_tasks_and_providers"})
    return width


def submit_swe_wave(pool, lanes, pending, progress, run, verified, offline, go, width):
    # Each provider uses one network, even if the second model is waiting for its allowance.
    active_models = {row["model"] for row in pending}
    limited = {model: envs[:1] for model, envs in lane_envs(lanes).items() if model in active_models}
    width = min(width, len(pending))
    if width == 2 and go and series.quota_blocked(go.usage()):
        width = 1
    record_scheduler_event(run, {"event": "swe_wave", "parallelism": width,
                                 "conditions": [series.key(row) for row in pending]})
    submit_lanes(pool, limited, pending, progress, run, verified, offline, go, serial=width == 1, swe_wave=True)


def parallel_run(run, secret, pilots, *, offline=False, retry_deferred=False, cloud_agents=3):
    run.mkdir(mode=0o700, parents=True, exist_ok=True)
    rows = series.plan()
    if offline:
        rows = [r for r in rows if r["family"] == "ticket_history" and r["repeat"] == 1 and r["reasoning"]]
    verified = {} if offline else series.profiles(pilots)
    modes = {v for v in (True, False) if all((model, v) in verified for model in series.MODELS)}
    if not offline and not modes:
        raise RuntimeError("No matching provider mode passed the live pilot")
    go = None if offline else series.HostedClient(series.DEEPSEEK, series.credentials(secret)["go"])
    before = run / "superset-before"
    current = None
    with (PREVIOUS / ".work/batch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        series.atomic_json(run / "plan.json", rows)
        progress = {} if offline else series.recover_recorded_episodes(run, rows)
        deferred = set() if retry_deferred else deferred_conditions(run)
        policy = {"started": time.time(), "previous_records": sum(map(len, progress.values())),
                  "parallel_practice": len(LANES), "parallel_swe_max": 2, "networks": [name for name, _ in LANES],
                  "scheduling": "independent_model_lanes"}
        if not (run / "parallel-policy.json").is_file():
            series.atomic_json(run / "parallel-policy.json", policy)
        with (run / "parallel-launches.jsonl").open("a") as log:
            log.write(json.dumps(policy) + "\n")
            log.flush()
            os.fsync(log.fileno())
        if go and not (run / "go-usage-before.json").is_file():
            series.atomic_json(run / "go-usage-before.json", go.usage())
        with isolated_services(run, secret, offline) as lanes:
            lanes[series.MODELS[0]] = lanes[series.MODELS[0]][:cloud_agents]
            record_scheduler_event(run, {"event": "configured_agent_slots",
                                         "slots": {model: len(slots) for model, slots in lanes.items()}})
            width = sum(map(len, lane_envs(lanes).values()))
            with ProcessPoolExecutor(max_workers=width, mp_context=multiprocessing.get_context("spawn")) as pool:
                try:
                    if any(r["family"] == "bi" for r in rows):
                        series.fixture.snapshot(before)
                    practice_checked = False
                    swe_width = None
                    for group in bundles(rows):
                        if not offline and not practice_checked and group[0]["family"] == "swe":
                            remaining = unfinished_practice(rows, progress, modes)
                            series.atomic_json(run / "practice-completion.json", {"time": time.time(), "remaining": remaining})
                            if remaining:
                                raise RuntimeError(f"SWE waits for {len(remaining)} unfinished practical conditions")
                            practice_checked = True
                        pending = []
                        for row in group:
                            prior = progress.get(series.key(row), [])
                            last = prior[-1] if prior else {}
                            if row["family"] == "swe" and row["case_id"] not in series.SWE_PROMPTS:
                                if not prior:
                                    series.append(run, dict(row, status="excluded", kind="excluded",
                                                            error="outside_allowed_benchmark_scope", mode="live"))
                                continue
                            if not offline and row["reasoning"] not in modes:
                                continue
                            if last.get("sandbox_retained"):
                                raise RuntimeError("Recover the retained native sandbox before scheduling another")
                            if last.get("attempt") in deferred:
                                continue
                            if not prior or rerun_reason(last):
                                pending.append(row)
                        if not pending:
                            continue
                        if pending[0]["family"] == "swe":
                            if swe_width is None:
                                swe_width = swe_policy(run)
                            submit_swe_wave(pool, lanes, pending, progress, run, verified, offline, go, swe_width)
                            continue
                        row = next((item for item in pending if item["family"] == "bi"), None)
                        if row is not None and row["case_id"] != current:
                            empty_lanes()
                            current = row["case_id"]
                            receipt = series.fixture.install(WORK / "bi-slide-v1/private/cases" / f"{current}.json")
                            series.atomic_json(run / f"{current}-fixture.json", receipt)
                        submit_lanes(pool, lanes, pending, progress, run, verified, offline, go)
                finally:
                    try:
                        if current is not None:
                            empty_lanes()
                            series.atomic_json(run / "superset-restored.json", series.fixture.restore(before))
                    finally:
                        if go:
                            try:
                                series.atomic_json(run / "go-usage-after.json", go.usage())
                            except OSError:
                                pass
                        series.write(run)


def launch(pool, env, row, progress, run, verified, offline, width):
    prior = progress.get(series.key(row), [])
    settings = dict(row, series=run.name, parallelism=width)
    if row["family"] == "swe":
        settings["swe_websearch"] = False
    if prior and any(previous.get("agent_started") or previous.get("model_requests") or previous.get("http_error_responses")
                     for previous in prior):
        settings.update(replaces_technical_attempt=prior[-1]["attempt"], rerun_reason=rerun_reason(prior[-1]))
    if not offline:
        settings["provider_parameters"] = verified[(row["model"], row["reasoning"])]
    print("Starting", *series.key(row), env["STUDIO_SANDBOX_NETWORK"], flush=True)
    return pool.submit(worker, settings, None, "smoke" if offline else "live", env)


def record_job(job, row, progress, run, offline):
    """Durably record the returned episode before deciding whether to schedule a retry."""
    path, result = job.result()
    entry = {**row, **result, "attempt": str(path), "kind": "technical_rerun" if result.get("replaces_technical_attempt") else "fresh",
             "swe_resolved": result.get("resolved")}
    if offline:
        with (run / "smoke.jsonl").open("a") as report:
            report.write(json.dumps(entry, ensure_ascii=False) + "\n")
    else:
        series.append(run, entry)
    progress.setdefault(series.key(row), []).append(entry)
    print("Recorded", path.name, entry["status"], entry.get("visible_final"), flush=True)
    if entry.get("sandbox_retained") or entry["status"] == "global_budget_checkpoint":
        raise RuntimeError(entry["status"])
    if entry.get("agent_started") and not entry.get("session_verified"):
        raise RuntimeError(f"Native session archive unavailable: {path.name}")
    if entry["status"] == "environment_error" and not entry.get("agent_started"):
        raise RuntimeError(f"Sandbox setup failed before inference: {path.name}")
    if offline and not (entry["status"] == "finished" and entry.get("visible_final")
                        and entry.get("session_verified") and (path / "isolation.log").is_file()):
        raise RuntimeError(f"Offline isolation or session test failed: {path.name}")
    if not offline and (reason := rerun_reason(entry)):
        if (entry.get("http_error_responses") and entry["status"] in ("finished", "agent_error")
                and not (entry.get("error") or entry.get("assessment_error") or entry.get("browser_capture") == "error"
                         or entry.get("evaluation_status") == "environment_error")):
            return "provider_http_failure"
        if run.name == "practice-ten" or run.name.startswith(("practice-extra-r", "swe-extra-r")):
            if reason in ("native_error_without_answer", "generation_length", "provider returned an empty invalid finish",
                          "model transport error", "native session write failed before the final answer"):
                return "native_or_transport_failure"
            if reason == "evaluation infrastructure error" and entry.get("browser_capture") == "error":
                return "browser_capture_failure"
        if entry["status"] != "quota_checkpoint" and result.get("replaces_technical_attempt"):
            raise RuntimeError(f"Technical rerun needs diagnosis: {path.name}: {reason}")
        return reason
    return None


QUOTA_POLL_SECONDS = 60
ARCHIVE_RESERVE_BYTES = 450 * 1024**2
PROVIDER_RETRY_SECONDS = 15
PROVIDER_FAILURE_LIMIT = 3
RETRY_EVENTS = {"provider_http_failure": "provider_retry", "native_or_transport_failure": "native_retry",
                "browser_capture_failure": "capture_retry"}

def temporary_quota_error(error):
    if isinstance(error, HTTPError):
        return error.code in (408, 429, 500, 502, 503, 504)
    return isinstance(error, (OSError, http.client.HTTPException))


def record_scheduler_event(run, event):
    with (run / "scheduler-events.jsonl").open("a", encoding="utf-8") as out:
        out.write(json.dumps({"time": time.time(), **event}) + "\n")
        out.flush()
        os.fsync(out.fileno())


def record_disk_event(run, state, free_bytes, active, queued):
    record_scheduler_event(run, {"event": "disk_backpressure", "state": state,
                                 "free_bytes": free_bytes, "reserve_bytes": ARCHIVE_RESERVE_BYTES,
                                 "active_episodes": active, "queued_conditions": queued})
    print("Disk", state, f"{free_bytes // 1024**2} MiB free; {active} active; {queued} queued", flush=True)


def submit_lanes(pool, lanes, pending, progress, run, verified, offline, go=None, *,
                 serial=False, swe_wave=False, later_file_tasks=()):
    """Fill each model's independent FIFO whenever one of its isolated lanes is free."""
    available = {model: deque(envs) for model, envs in lane_envs(lanes).items()}
    queues = {model: deque() for model in available}
    extra_files = {model: deque() for model in available}
    current = {series.key(row) for row in pending}
    later_keys = set()
    for row in pending:
        queues[row["model"]].append(row)
    for row in later_file_tasks:
        identity = series.key(row)
        if (row["family"] not in ("frontend", "ticket_history") or swe_wave or serial
                or identity in current or identity in later_keys):
            raise ValueError("Only distinct later file-based tasks may overlap the current BI snapshot")
        later_keys.add(identity)
        extra_files[row["model"]].append(row)
    for model, queue in queues.items():
        if queue and not available[model]:
            raise ValueError(f"No isolated lane for {model}")
    width = 1 if serial else sum(map(len, available.values()))
    futures, errors = {}, []
    deferred_retries, provider_failures = {}, Counter()
    retry_go_at = 0.0
    disk_waiting = False

    def disk_available():
        nonlocal disk_waiting
        free = shutil.disk_usage(WORK).free
        queued = sum(map(len, queues.values())) + len(deferred_retries)
        if free < ARCHIVE_RESERVE_BYTES:
            if not futures:
                record_disk_event(run, "insufficient_after_drain", free, 0, queued)
                raise RuntimeError(f"Archive reserve unavailable after all active episodes returned: {free // 1024**2} MiB free")
            if not disk_waiting:
                record_disk_event(run, "waiting_for_active", free, len(futures), queued)
                disk_waiting = True
            return False
        if disk_waiting:
            record_disk_event(run, "recovered", free, len(futures), queued)
            disk_waiting = False
        return True

    while futures or (not errors and (any(queues.values()) or deferred_retries)):
        try:
            if not errors and not any(job.done() for job in futures):
                now = time.monotonic()
                for key, (ready_at, row) in list(deferred_retries.items()):
                    if ready_at <= now:
                        queues[row["model"]].append(row)
                        del deferred_retries[key]
                for model, free in available.items():
                    queue = queues[model]
                    if not free or not (queue or (current and extra_files[model])) or (serial and futures):
                        continue
                    if not disk_available():
                        break
                    if go and model == series.DEEPSEEK:
                        if time.monotonic() < retry_go_at:
                            continue
                        try:
                            meters = go.usage()
                        except (OSError, http.client.HTTPException) as error:
                            if not temporary_quota_error(error):
                                raise
                            record_scheduler_event(run, {"event": "quota_observation_retry",
                                                         "error": type(error).__name__,
                                                         "http_status": getattr(error, "code", None),
                                                         "retry_delay_s": QUOTA_POLL_SECONDS})
                            retry_go_at = time.monotonic() + QUOTA_POLL_SECONDS
                            continue
                        blocked = series.quota_blocked(meters)
                        if blocked:
                            series.atomic_json(run / "go-wait.json", {"time": time.time(), "meters": meters, "blocked": blocked})
                            retry_go_at = time.monotonic() + QUOTA_POLL_SECONDS
                            continue
                        retry_go_at = 0.0
                    while free and (queue or (current and extra_files[model])) and (not serial or not futures):
                        if not disk_available():
                            break
                        launch_width = min(width, len(futures) + sum(map(len, queues.values()))) if swe_wave else width
                        if queue:
                            row = queue.popleft()
                        else:
                            row = extra_files[model].popleft()
                            record_scheduler_event(run, {"event": "file_work_during_snapshot",
                                                         "condition": series.key(row)})
                        env = free.popleft()
                        job = launch(pool, env, row, progress, run, verified, offline, launch_width)
                        futures[job] = (row, env)
                    if disk_waiting:
                        break
        except Exception as exc:
            errors.append(exc)
        now = time.monotonic()
        wakeups = [instant for instant, _ in deferred_retries.values()]
        if retry_go_at > now:
            wakeups.append(retry_go_at)
        timeout = max(0, min(wakeups) - now) if wakeups and not errors and not disk_waiting else None
        if not futures:
            if timeout is not None:
                time.sleep(timeout)
            continue
        try:
            job = next(as_completed(tuple(futures), timeout=timeout))
        except TimeoutError:
            continue
        row, env = futures.pop(job)
        available[row["model"]].append(env)
        try:
            reason = record_job(job, row, progress, run, offline)
            if reason in RETRY_EVENTS:
                key = series.key(row)
                provider_failures[key] += 1
                count = provider_failures[key]
                delay = PROVIDER_RETRY_SECONDS * 2 ** (count - 1) if count < PROVIDER_FAILURE_LIMIT else None
                state = "scheduled" if delay is not None else "deferred"
                latest = progress[key][-1]
                record_scheduler_event(run, {"event": RETRY_EVENTS[reason],
                                             "reason": reason, "state": state, "condition": key,
                                             "attempt": latest["attempt"], "failed_episodes": count,
                                             "http_error_responses": latest["http_error_responses"], "retry_delay_s": delay})
                print("Provider retry", state, *key, f"after {count} failed episode(s)", flush=True)
                if delay is not None:
                    deferred_retries[key] = (time.monotonic() + delay, row)
                else:
                    current.discard(key)
            elif reason:
                queues[row["model"]].appendleft(row)
            else:
                current.discard(series.key(row))
        except Exception as exc:
            errors.append(exc)
    if errors:
        raise RuntimeError("Parallel batch stopped after all current episodes returned") from errors[0]


def submit_pair(pool, lanes, pending, progress, run, verified, offline, go=None):
    return submit_lanes(pool, lanes, pending, progress, run, verified, offline, go,
                        serial=all(row["family"] == "swe" for row in pending))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--pilots", nargs="*", type=Path, default=[])
    parser.add_argument("--credentials", type=Path, default=WORK / "private/providers.json")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--retry-deferred", action="store_true", help="Retry conditions deferred after repeated API failures")
    parser.add_argument("--cloud-agents", type=int, choices=(1, 2, 3), default=3,
                        help="Maximum number of GigaChat conversations sharing the provider connection.")
    args = parser.parse_args()
    parallel_run(args.run.resolve(), args.credentials.resolve(), args.pilots, offline=args.offline,
                 retry_deferred=args.retry_deferred, cloud_agents=args.cloud_agents)
