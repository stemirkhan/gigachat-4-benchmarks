"""Run the hosted comparison with frozen cases, native archives and a durable ledger."""

import argparse
from contextlib import contextmanager, ExitStack
import fcntl
import itertools
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

from attempt import SWE_PROMPTS, AGENTS, MODELS, PREVIOUS, atomic_json, run_attempt
from hosted_gateway import DEEPSEEK, HostedClient, credentials, quota_blocked
from hosted_report import key, write

from suite import fixture


ROOT = Path(__file__).resolve().parent
WORK = ROOT / ".work"
CASES = (("bi", "case-01"), ("bi", "case-02"), ("bi", "case-03"),
         ("ticket_history", "ticket_history"), ("frontend", "frontend"))
NETWORK = "gigachat-agent-net"


def plan():
    rows = []
    for (family, case), agent, mode, repeat in itertools.product(CASES, AGENTS, (True, False), (1, 2)):
        # Reverse model order for the second repeat.
        for model in MODELS if repeat == 1 else reversed(MODELS):
            rows.append(dict(family=family, case_id=case, model=model, agent=agent, reasoning=mode, repeat=repeat))
    for task in json.loads((PREVIOUS / "swerebench/selection.json").read_bytes())["selected"]:
        for model in MODELS:
            rows.append(dict(family="swe", case_id=task["instance_id"], model=model, agent="opencode",
                             reasoning=True, repeat=1))
    return rows


def profiles(inputs):
    verified = {}
    for source in inputs:
        for row in json.loads((source / "results.json").read_bytes()):
            if row["passed"]:
                verified[(row["model"], row["reasoning"])] = row["provider_parameters"]
    return verified


def append(run, row):
    with (run / "episodes.jsonl").open("a") as out:
        out.write(json.dumps(row, ensure_ascii=False) + "\n")
        out.flush()
        os.fsync(out.fileno())
    write(run)


def recover_recorded_episodes(run, planned):
    """Reconcile a result saved just before an interrupted ledger update."""
    known = {key(row) for row in planned}
    ledger = run / "episodes.jsonl"
    progress = {}
    seen = set()
    if ledger.exists():
        for row in map(json.loads, ledger.read_text().splitlines()):
            progress.setdefault(key(row), []).append(row)
            if row.get("attempt"):
                seen.add(Path(row["attempt"]).resolve())
    recovered = []
    for path in (WORK / "attempts").glob("hosted-*/settings.json"):
        settings = json.loads(path.read_bytes())
        attempt = path.parent.resolve()
        if settings.get("series") != run.name or settings.get("mode") != "live" or attempt in seen:
            continue
        if not (attempt / "result.json").is_file() and (attempt / "agent-start.json").is_file():
            raise RuntimeError(f"Native episode needs recovery before scheduling: {attempt.name}")
        if not (attempt / "result.json").is_file():
            continue
        row = json.loads((attempt / "result.json").read_bytes())
        if key(row) not in known:
            raise ValueError(f"Unexpected result in the current series: {attempt.name}")
        kind = "technical_rerun" if settings.get("replaces_technical_attempt") else ("resume" if row.get("parent") else "fresh")
        recovered.append(dict(row, attempt=str(attempt), kind=kind,
                              swe_resolved=row.get("resolved")))
    for row in sorted(recovered, key=lambda x: (Path(x["attempt"]) / "result.json").stat().st_mtime):
        append(run, row)
        progress.setdefault(key(row), []).append(row)
    return progress


def ready(socket, process):
    for _ in range(100):
        if socket.is_socket():
            return
        if process.poll() is not None:
            raise RuntimeError("The local API bridge stopped")
        time.sleep(0.1)
    raise TimeoutError("The local API bridge did not create its socket")


def terminate(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(12)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


@contextmanager
def services(run, secret, offline):
    bridge = PREVIOUS / "runner/bridge.py"
    with tempfile.TemporaryDirectory(prefix="studio-hosted-") as temp, ExitStack() as cleanup:
        sockets = Path(temp)
        logs = cleanup.enter_context((run / "relay.log").open("ab"))
        args = [sys.executable, str(ROOT / "hosted_gateway.py"), "--work", str(WORK),
                "--socket", str(sockets / "model.sock")]
        args += ["--offline"] if offline else ["--credentials", str(secret)]
        model = subprocess.Popen(args, stdout=logs, stderr=logs)
        cleanup.callback(terminate, model)
        mcp = subprocess.Popen([sys.executable, str(bridge), "host", str(sockets / "mcp.sock"),
                                "15008", "--probe-file", str(sockets / "mcp.probe")],
                               stdout=logs, stderr=logs)
        cleanup.callback(terminate, mcp)
        ready(sockets / "model.sock", model)
        ready(sockets / "mcp.sock", mcp)
        name = f"gigachat-hosted-{run.name}".lower()
        script = ("python /bridge.py sandbox /relays/mcp.sock 5008 & "
                  "exec python /bridge.py sandbox /relays/model.sock 8080")
        subprocess.run(["podman", "run", "-d", "--pull=never", "--http-proxy=false", "--name", name,
                        "--network", NETWORK, "--network-alias", "inference", "--network-alias", "superset-mcp",
                        "--userns", "keep-id", "--user", f"{os.getuid()}:{os.getgid()}",
                        "--cap-drop", "all", "--security-opt", "no-new-privileges",
                        "-v", f"{sockets}:/relays:ro", "-v", f"{bridge}:/bridge.py:ro",
                        "--entrypoint", "/bin/sh", "docker.io/library/python:3.12-slim-bookworm", "-ec", script],
                       check=True, stdout=logs, stderr=logs, timeout=30)
        cleanup.callback(subprocess.run, ["podman", "rm", "-f", name], stdout=logs, stderr=logs, timeout=30)
        yield sockets / "mcp.probe"


def run_series(run, secret, pilots, *, offline=False):
    run.mkdir(mode=0o700, parents=True, exist_ok=True)
    rows = plan()
    if offline:
        rows = [r for r in rows if r["reasoning"] and r["repeat"] == 1
                and ((r["family"], r["case_id"], r["agent"]) == ("bi", "case-01", "dsh")
                     or (r["family"], r["agent"]) in (("ticket_history", "pi"), ("frontend", "opencode")))]
        rows = rows[::2]
    atomic_json(run / "plan.json", rows)
    write(run)
    verified = {} if offline else profiles(pilots)
    common = {mode for mode in (True, False) if all((model, mode) in verified for model in MODELS)}
    if not offline and not common:
        raise RuntimeError("No matching provider mode passed the live pilot")
    atomic_json(run / "provider-profiles.json", {
        "common_reasoning_modes": sorted(common),
        "verified_profiles": [{"model": model, "reasoning": mode, "parameters": params}
                              for (model, mode), params in verified.items()],
        "pilot_receipts": [str(path.resolve() / "results.json") for path in pilots],
    })
    go = None if offline else HostedClient(DEEPSEEK, credentials(secret)["go"])
    if go:
        atomic_json(run / "go-usage-before.json", go.usage())
    before = run / "superset-before"
    current = None
    with (PREVIOUS / ".work/batch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        progress = {} if offline else recover_recorded_episodes(run, rows)
        with services(run, secret, offline):
            try:
                # Preserve the actual starting state for this run, even if an older backup exists.
                if any(r["family"] == "bi" for r in rows):
                    fixture.snapshot(before)
                for row in rows:
                    prior = progress.get(key(row), [])
                    last = prior[-1] if prior else {}
                    if row["family"] == "swe" and row["case_id"] not in SWE_PROMPTS:
                        if not prior:
                            append(run, dict(row, status="excluded", kind="excluded",
                                             error="outside_allowed_benchmark_scope", mode="live"))
                        continue
                    if not offline and row["reasoning"] not in common:
                        continue
                    if prior and (not last.get("retryable") or len(prior) > 1):
                        continue
                    if last.get("sandbox_retained"):
                        raise RuntimeError("Recover the retained native sandbox before scheduling another")
                    if shutil.disk_usage(WORK).free < 450 * 1024**2:
                        raise RuntimeError("Local disk reached the archive reserve")
                    if row["model"] == DEEPSEEK and go and quota_blocked(go.usage()):
                        raise RuntimeError("The Go allowance reserve was reached")
                    if row["family"] == "bi" and row["case_id"] != current:
                        receipt = fixture.install(WORK / "bi-slide-v1/private/cases" / f"{row['case_id']}.json")
                        current = row["case_id"]
                        atomic_json(run / f"{current}-fixture.json", receipt)
                    settings = dict(row, series=run.name)
                    if not offline:
                        settings["provider_parameters"] = verified[(row["model"], row["reasoning"])]
                    parent = Path(last["attempt"]) if last.get("retryable") else None
                    print("Starting", *key(row), flush=True)
                    while True:
                        attempt, result = run_attempt(WORK, settings, mode="smoke" if offline else "live", parent=parent)
                        entry = {**row, **result, "attempt": str(attempt), "kind": "resume" if parent else "fresh",
                                 "swe_resolved": result.get("resolved")}
                        if offline:
                            with (run / "smoke.jsonl").open("a") as out:
                                out.write(json.dumps(entry, ensure_ascii=False) + "\n")
                        else:
                            append(run, entry)
                        progress.setdefault(key(row), []).append(entry)
                        print("Recorded", attempt.name, entry["status"], entry.get("visible_final"), flush=True)
                        if entry.get("sandbox_retained"):
                            raise RuntimeError("Session export failed, sandbox was retained")
                        if entry["status"] in ("quota_checkpoint", "global_budget_checkpoint"):
                            raise RuntimeError(entry["status"])
                        if (not entry.get("retryable") or parent or offline
                                or not entry.get("session_verified")):
                            break
                        parent = attempt
            finally:
                try:
                    if current is not None:
                        atomic_json(run / "superset-restored.json", fixture.restore(before))
                finally:
                    if go:
                        try:
                            atomic_json(run / "go-usage-after.json", go.usage())
                        except OSError:
                            pass
                    write(run)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--pilots", nargs="*", type=Path, default=[])
    parser.add_argument("--credentials", type=Path, default=WORK / "private/providers.json")
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    run_series(args.run.resolve(), args.credentials.resolve(), args.pilots, offline=args.offline)
