"""Run unstarted file-only conditions during a verified hosted-series drain."""

import argparse
from collections import Counter, deque
from concurrent.futures import ProcessPoolExecutor, as_completed
import fcntl
import json
import multiprocessing
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import time

import parallel_series as parallel
from sandbox.lanes import HANDOFF_LANES, LANES


series = parallel.series
RUN = series.WORK / "series-20261206-live"
OLD_UNIT = "studio-gigachat-series-20261206.service"
PACED_UNIT = "studio-gigachat-series-20261206-paced.service"
FAMILIES = frozenset({"ticket_history", "frontend"})


def unit_state(unit):
    response = subprocess.run(["systemctl", "--user", "show", unit, "--no-pager", "-p", "ActiveState", "-p", "InvocationID",
                               "-p", "SubState", "-p", "MainPID"],
                              capture_output=True, text=True, timeout=15, check=True)
    return dict(line.split("=", 1) for line in response.stdout.splitlines())


def batch_busy():
    with (series.PREVIOUS / ".work/batch.lock").open("rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def current_invocation():
    old = unit_state(OLD_UNIT)
    next_unit = unit_state(PACED_UNIT)
    waiting_for_batch = (next_unit.get("ActiveState") == "activating" and next_unit.get("SubState") == "start-pre"
                         and next_unit.get("MainPID") == "0")
    if old.get("ActiveState") != "active" or not (waiting_for_batch or next_unit.get("ActiveState") in ("inactive", "failed")):
        return None
    invocation = old.get("InvocationID", "")
    if not re.fullmatch(r"[a-f0-9]{32}", invocation):
        return None
    drain = series.WORK / ("drain-" + invocation)
    try:
        info = drain.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or not batch_busy():
        return None
    return invocation


def frozen_work(run):
    """Take a single scheduling view while both controllers honor the fixture lock."""
    ledger = (run / "episodes.jsonl").read_bytes()
    # The draining controller may append its terminal row during this read. Ordinarily
    # settings already cover that condition. Decline a torn snapshot anyway.
    if not ledger.endswith(b"\n"):
        raise ValueError("Series ledger has an incomplete line")
    seen = {series.key(json.loads(line)) for line in ledger.splitlines() if line.strip()}
    unfinished = []
    for settings in (series.WORK / "attempts").glob("hosted-*/settings.json"):
        row = json.loads(settings.read_bytes())
        if row.get("series") != run.name or row.get("mode") != "live":
            continue
        seen.add(series.key(row))
        if (settings.parent / "sandbox.json").is_file() and not (settings.parent / "result.json").is_file():
            unfinished.append((settings.parent, row))
    profiles = json.loads((run / "provider-profiles.json").read_bytes())
    verified = {(item["model"], item["reasoning"]): item["parameters"] for item in profiles["verified_profiles"]}
    if True not in profiles["common_reasoning_modes"] or any((model, True) not in verified for model in series.MODELS):
        raise ValueError("Both providers must have the archived common reasoning profile")
    frozen = [row for row in json.loads((run / "plan.json").read_bytes())
              if row["family"] in FAMILIES and row["reasoning"] is True]
    canonical = {series.key(row) for row in series.plan() if row["family"] in FAMILIES and row["reasoning"] is True}
    if len(frozen) != len(canonical) or {series.key(row) for row in frozen} != canonical:
        raise ValueError("Saved practice plan differs from the frozen comparison")
    pending = [row for phase in parallel.bundles(frozen) for row in phase if series.key(row) not in seen]
    return pending, unfinished, verified


def checked_old_agents(unfinished):
    if not unfinished or any(row["family"] not in FAMILIES for _, row in unfinished):
        return []
    main_networks = {name for name, _ in LANES}
    if any(row.get("sandbox_network") not in main_networks for _, row in unfinished):
        return []
    runtime = dict(os.environ, CONTAINERS_CONF_OVERRIDE=str(parallel.SANDBOX / ".work/podman.conf"))
    active = parallel.podman("ps", "--filter", "name=sandbox-", "--format", "{{.Names}}", capture_output=True,
                            text=True, env=runtime).stdout.splitlines()
    return [path for path, _ in unfinished if (path / "agent-start.json").is_file() and not (path / "result.json").is_file()
            and "sandbox-" + json.loads((path / "sandbox.json").read_bytes())["id"] in active]


def audit(directory, event, **data):
    with (directory / "audit.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"time": time.time(), "event": event, **data}, ensure_ascii=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def overlap(pool, lanes, pending, old, run, directory, verified, go):
    available = {model: deque(values) for model, values in lanes.items()}
    queues = {model: deque(row for row in pending if row["model"] == model) for model in lanes}
    if {model: len(values) for model, values in available.items()} != dict(zip(series.MODELS, (2, 3), strict=True)):
        raise ValueError("Unexpected auxiliary lane allocation")
    active = {}
    stop = None
    counts = Counter()

    def old_still_pending():
        return any(not (path / "result.json").is_file() for path in old)

    def stop_launches(reason):
        nonlocal stop
        if stop is None:
            stop = reason
            audit(directory, "dispatch_stopped", reason=reason, active=len(active), queued=sum(map(len, queues.values())))

    while active or (stop is None and any(queues.values())):
        try:
            if stop is None and any(queues.values()) and not any(job.done() for job in active):
                if not old_still_pending():
                    stop_launches("previous_agent_finished")
                elif shutil.disk_usage(series.WORK).free < parallel.ARCHIVE_RESERVE_BYTES:
                    stop_launches("archive_disk_reserve")
                elif queues[series.DEEPSEEK] and available[series.DEEPSEEK] and series.quota_blocked(go.usage()):
                    stop_launches("go_quota_checkpoint")
                if stop is None:
                    for model, slots in available.items():
                        queue = queues[model]
                        while slots and queue:
                            if not old_still_pending():
                                stop_launches("previous_agent_finished")
                                break
                            if shutil.disk_usage(series.WORK).free < parallel.ARCHIVE_RESERVE_BYTES:
                                stop_launches("archive_disk_reserve")
                                break
                            row, env = queue.popleft(), slots.popleft()
                            settings = {**row, "series": run.name, "parallelism": 6,
                                        "provider_parameters": verified[(model, row["reasoning"])]}
                            job = pool.submit(parallel.worker, settings, None, "live", env)
                            active[job] = row, env
                            audit(directory, "submitted", condition=row, network=env["STUDIO_SANDBOX_NETWORK"])
                            counts["submitted"] += 1
                        if stop is not None:
                            break
        except Exception as error:
            stop_launches(f"dispatch_error:{type(error).__name__}")
        if not active:
            continue
        job = next(as_completed(tuple(active)))
        row, env = active.pop(job)
        available[row["model"]].append(env)
        try:
            path, result = job.result()
            saved = json.loads((path / "result.json").read_bytes())
            if (path.parent.resolve() != (series.WORK / "attempts").resolve() or saved != result
                    or saved.get("series") != run.name or series.key(saved) != series.key(row)
                    or saved.get("kind") != "original" or saved.get("replaces_technical_attempt") or saved.get("parent")):
                raise ValueError("Saved attempt cannot be recovered as a fresh condition")
            audit(directory, "recorded", condition=row, attempt=path.name, kind="fresh", status=saved["status"],
                  session_verified=saved.get("session_verified"), visible_final=saved.get("visible_final"),
                  model_requests=saved.get("model_requests"), http_error_responses=saved.get("http_error_responses"),
                  duration_s=saved.get("duration_s"), input_tokens=saved.get("input_tokens_recorded"),
                  output_tokens=saved.get("output_tokens_recorded"))
            counts["recorded"] += 1
            reason = parallel.rerun_reason(saved)
            if reason or saved.get("sandbox_retained") or not saved.get("session_verified"):
                stop_launches(reason or "native_session_export_incomplete")
        except Exception as error:
            audit(directory, "result_error", condition=row, error=type(error).__name__)
            stop_launches(f"result_error:{type(error).__name__}")
    audit(directory, "finished", reason=stop or "no_remaining_auxiliary_conditions", **counts)


def handoff(run, secret):
    if run.resolve() != RUN.resolve():
        raise ValueError("This handoff is tied to the active flagship series")
    with series.fixture.exclusive():
        invocation = current_invocation()
        if invocation is None:
            print("Handoff skipped: the previous service is not draining exclusively", flush=True)
            return
        pending, unfinished, verified = frozen_work(run)
        old = checked_old_agents(unfinished) if pending else []
        if not old:
            print("Handoff skipped: no auxiliary work or verified active file-only agent", flush=True)
            return
        directory = run / "handoff-practice"
        directory.mkdir(mode=0o700, exist_ok=True)
        audit(directory, "started", previous_invocation=invocation, old_attempts=[path.name for path in old],
              eligible=len(pending))
        go = series.HostedClient(series.DEEPSEEK, series.credentials(secret)["go"])
        with parallel.isolated_services(directory, secret, False, channels=HANDOFF_LANES, with_mcp=False) as lanes:
            with ProcessPoolExecutor(max_workers=5, mp_context=multiprocessing.get_context("spawn")) as pool:
                overlap(pool, lanes, pending, old, run, directory, verified, go)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", nargs="?", type=Path, default=RUN)
    parser.add_argument("--credentials", type=Path, default=series.WORK / "private/providers.json")
    args = parser.parse_args()
    handoff(args.run.resolve(), args.credentials.resolve())
