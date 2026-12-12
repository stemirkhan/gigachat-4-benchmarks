"""Extend the audited December comparison with fresh repeats on its existing inputs."""

import argparse
from concurrent.futures import ProcessPoolExecutor
import csv
import fcntl
import hashlib
import http.client
import itertools
import json
import multiprocessing
from pathlib import Path
import time

import attempt
import parallel_series as pairs
import run_series as series


ROOT = series.ROOT
WORK = series.WORK
BASE = WORK / "series-20261206-live"
EXPORT = ROOT / "results/series-2026-12-06"
RUN = WORK / "practice-ten"
SECRET = WORK / "private/providers.json"
SWE = ("teng-lin__notebooklm-py-826", "langchain-ai__deepagents-3866")

class PendingTechnicalConditions(RuntimeError):
    """A batch returned with documented technical conditions still awaiting execution."""


def swe_deferred():
    return (RUN / "swe-deferred.json").is_file()


def extra_stopped():
    return (RUN / "extra-stopped.json").is_file()


def read(path):
    return json.loads(path.read_bytes())


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def frozen(path, value):
    if path.exists():
        if read(path) != value:
            raise ValueError(f"Frozen series data changed: {path.name}")
    else:
        series.atomic_json(path, value)


def plan():
    rows = []
    for (family, case), repeat in itertools.product(series.CASES, range(3, 11)):
        for offset in range(len(attempt.AGENTS)):
            agent = attempt.AGENTS[(repeat - 3 + offset) % len(attempt.AGENTS)]
            for model in attempt.MODELS if repeat % 2 else reversed(attempt.MODELS):
                rows.append(dict(family=family, case_id=case, model=model, agent=agent, reasoning=True, repeat=repeat))
    for repeat, case, model in itertools.product(range(2, 10), SWE, attempt.MODELS):
        rows.append(dict(family="swe", case_id=case, model=model, agent="opencode", reasoning=True, repeat=repeat))
    return rows


def prepare():
    RUN.mkdir(mode=0o700, exist_ok=True)
    original = EXPORT / "measurements.csv"
    if digest(original) != read(EXPORT / "summary.json")["provenance"]["exported_csv_sha256"]:
        raise ValueError("The audited baseline measurements changed")
    audit = read(BASE / "final-audit.json")
    if not audit["final_complete"] or audit["integrity_problems"]:
        raise ValueError("The December baseline is incomplete")
    profiles = read(BASE / "provider-profiles.json")
    if digest(BASE / "provider-profiles.json") != audit["provider_profiles_sha256"]:
        raise ValueError("The original provider profiles changed")
    verified = {(p["model"], p["reasoning"]): p["parameters"] for p in profiles["verified_profiles"]}
    index = {p.name.rsplit("-", 1)[-1]: p for p in (WORK / "attempts").glob("hosted-*")}
    pack = WORK / "bi-slide-v1"
    bi_manifest = read(pack / "manifest.json")
    if any(digest(pack / name) != checksum for name, checksum in bi_manifest["sha256"].items()):
        raise ValueError("The BI package failed its frozen hashes")
    inputs = {}
    image = read(WORK / "harness-images.json")["practice"]["image_id"]
    for family, case in series.CASES:
        if family == "bi":
            prompt = (pack / "public/task.md").read_text().strip()
            manifest = bi_manifest
        else:
            _, prompt, manifest = attempt.prepared_input(family)
        inputs[case] = (image, prompt, manifest)
    for case in SWE:
        _, overlay, manifest, prompt = attempt.swe_input(WORK, case)
        inputs[case] = (overlay["image_id"], prompt, manifest)
    expected = {(case, model, agent, repeat) for _, case in series.CASES for model in attempt.MODELS
                for agent in attempt.AGENTS for repeat in (1, 2)}
    expected.update((case, model, "opencode", 1) for case in SWE for model in attempt.MODELS)
    with original.open(newline="") as stream:
        for row in csv.DictReader(stream):
            case, model = row["case_id"], row["model"]
            expected.remove((case, model, row["agent"], int(row["repeat"])))
            path = index[row["attempt_id"]]
            source = read(path / "settings.json")
            actual = (source["image"], source["prompt_this_episode"], read(path / "input-manifest.json"))
            if (actual != inputs[case] or source["provider_parameters"] != verified[(model, True)]
                    or not source["reasoning"] or source["parent"] or not attempt.verified_archive(path)
                    or (row["family"] == "swe" and source.get("swe_websearch") is not False)):
                raise ValueError(f"Input, session or profile mismatch: {path.name}")
    if expected:
        raise ValueError("Historical iterations are missing")
    frozen(RUN / "baseline.json", {"csv_sha256": digest(original), "audit_sha256": digest(BASE / "final-audit.json"),
          "practice": 60, "swe": 4, "input_sha256": {c: hashlib.sha256(x[1].encode()).hexdigest() for c,x in inputs.items()},
          "same_inputs_as_baseline": True, "agent_timeout_seconds": None})
    frozen(RUN / "provider-profiles.json", profiles)
    rows = plan()
    frozen(RUN / "plan.json", rows)
    return rows, verified


def pending(group, progress):
    result = []
    for row in group:
        history = progress.get(series.key(row), [])
        if history and history[-1].get("sandbox_retained"):
            raise RuntimeError(f"An earlier sandbox needs recovery: {history[-1]['attempt']}")
        if not history:
            result.append(row)
            continue
        last = history[-1]
        if pairs.rerun_reason(last):
            result.append(row)
        elif not (last.get("status") == "finished" and last.get("visible_final") and last.get("session_verified")):
            raise RuntimeError(f"Inspect the native termination before deciding on a retry: {last['attempt']}")
    return result


def practical_groups(rows):
    practice = [row for row in rows if row["family"] != "swe"]
    independent = [row for row in practice if row["family"] != "bi"]
    for i, case in enumerate(("case-01", "case-02", "case-03")):
        bi = [row for row in practice if row["case_id"] == case]
        others = [row for row in independent if (row["repeat"] - 3) % 3 == i]
        yield list(pairs.interleave([bi, *([r for r in others if r["family"] == family]
                                         for family in ("ticket_history", "frontend"))]))


def swe_groups(rows):
    # Each simultaneous pair uses two different repositories. Alternate which model starts on each.
    indexed = {(r["repeat"], r["case_id"], r["model"]): r for r in rows if r["family"] == "swe"}
    for repeat in sorted({identity[0] for identity in indexed}):
        for offset in range(2):
            yield [indexed[(repeat, SWE[(repeat + offset + i) % 2], model)] for i, model in enumerate(attempt.MODELS)]


def preflight(slots=2):
    """Run different workloads together through the stock CLIs and a local model fixture."""
    directory = RUN / ("preflight" if slots == 2 else "preflight-4")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    sample = (("frontend", attempt.MODELS[0], "opencode"), ("ticket_history", attempt.MODELS[1], "pi"),
              ("ticket_history", attempt.MODELS[0], "dsh"), ("frontend", attempt.MODELS[1], "opencode"))[:slots]
    rows = [dict(family=f, case_id=f, model=m, agent=a, reasoning=True, repeat=1) for f, m, a in sample]
    with (series.PREVIOUS / ".work/batch.lock").open("a") as controller:
        fcntl.flock(controller, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pairs.isolated_services(directory, None, True, channels=pairs.LANES[:slots], with_mcp=True) as lanes:
            with ProcessPoolExecutor(max_workers=slots, mp_context=multiprocessing.get_context("spawn")) as pool:
                pairs.submit_lanes(pool, lanes, rows, {}, directory, {}, True)
    entries = [json.loads(line) for line in (directory / "smoke.jsonl").read_text().splitlines()][-slots:]
    if {series.key(row) for row in rows} != {series.key(row) for row in entries}:
        raise ValueError("Every offline preflight workload must finish")
    for row in entries:
        path = Path(row["attempt"])
        if (row["status"] != "finished" or not row["visible_final"] or not attempt.verified_archive(path)
                or (path / "isolation.log").read_text().count("peer relay isolated") != slots - 1):
            raise RuntimeError(f"Offline isolation or archive check failed in {path.name}")
    series.atomic_json(directory / "verified.json", {"time": time.time(), "mode": "scripted offline",
          "remote_model_calls": 0, "successful": len(entries), "attempts": [r["attempt"] for r in entries]})


def run(phase, slots):
    if phase == "swe" and swe_deferred():
        raise RuntimeError("Additional SWE repetitions have been deferred by the user")
    rows, verified = prepare()
    if phase == "swe":
        from practice_report import practice_ready
        if not practice_ready(RUN):
            raise RuntimeError("The full assessment of the 300 practical conditions is pending")
    elif not (RUN / ("preflight" if slots == 2 else "preflight-4") / "verified.json").is_file():
        raise RuntimeError("The offline practical preflight has not completed")
    execute(RUN, rows, verified, phase, slots)


def execute(directory, rows, verified, phase, slots):
    if phase == "swe" and swe_deferred():
        raise RuntimeError("Additional SWE repetitions have been deferred by the user")
    if phase == "practice":
        groups = list(practical_groups(rows))
    else:
        # The pinned repositories and evaluator use independent, fresh containers.
        # Give each provider its own FIFO so a completed task can release its slot.
        groups = [[row for wave in swe_groups(rows) for row in wave]]
    channels = pairs.LANES[:2 if phase == "swe" else slots]
    with (series.PREVIOUS / ".work/batch.lock").open("a") as controller:
        fcntl.flock(controller, fcntl.LOCK_EX | fcntl.LOCK_NB)
        progress = series.recover_recorded_episodes(directory, rows)
        go = series.HostedClient(series.DEEPSEEK, series.credentials(SECRET)["go"])
        if not (directory / "go-usage-before.json").is_file():
            save_usage(directory, go, "before")
        backup = directory / "superset-before"
        active_case = None
        swe_width = pairs.swe_policy(directory) if phase == "swe" else None
        # Throttling and full retries dominated the latest GigaChat sessions.
        # A longer admission spacing respects the provider without changing the task or its output budget.
        cloud_interval = 15
        pairs.record_scheduler_event(directory, {"event": "phase_started", "phase": phase, "slots": len(channels),
                                     "cloud_streams": 1, "cloud_min_interval_s": cloud_interval})
        with pairs.isolated_services(directory, SECRET, False, channels=channels,
                                     with_mcp=(phase == "practice"), cloud_interval=cloud_interval) as lanes:
            with ProcessPoolExecutor(max_workers=len(channels), mp_context=multiprocessing.get_context("spawn")) as pool:
                try:
                    for index, group in enumerate(groups):
                        to_do = pending(group, progress)
                        if not to_do:
                            continue
                        bi_case = next((r["case_id"] for r in to_do if r["family"] == "bi"), None)
                        if bi_case and bi_case != active_case:
                            pairs.empty_lanes(channels)
                            series.fixture.snapshot(backup)
                            active_case = bi_case
                            receipt = series.fixture.install(WORK / "bi-slide-v1/private/cases" / f"{bi_case}.json")
                            old = read(BASE / f"{bi_case}-fixture.json")
                            for field in ("case_id", "row_counts", "case_sha256", "database_id", "dataset_ids", "chart_id", "dashboard_id"):
                                if receipt[field] != old[field]:
                                    raise RuntimeError(f"BI fixture differs from the accepted baseline in {field}")
                            series.atomic_json(directory / f"{bi_case}-fixture.json", receipt)
                        if phase == "swe":
                            pairs.record_scheduler_event(directory, {"event": "independent_swe_lanes",
                                                         "parallelism": swe_width, "conditions": len(to_do)})
                            pairs.submit_lanes(pool, lanes, to_do, progress, directory, verified, False, go,
                                               serial=swe_width == 1, swe_wave=True)
                        else:
                            future_files = [r for later in groups[index + 1:] for r in later
                                            if r["family"] in ("frontend", "ticket_history")]
                            pairs.submit_lanes(pool, lanes, to_do, progress, directory, verified, False, go,
                                               later_file_tasks=pending(future_files, progress))
                finally:
                    if active_case:
                        pairs.empty_lanes(channels)
                        series.atomic_json(directory / "superset-restored.json", series.fixture.restore(backup))
        save_usage(directory, go, "after")
        series.write(directory)
        left = pending([r for r in rows if (r["family"] == "swe") == (phase == "swe")], progress)
        pairs.record_scheduler_event(directory, {"event": "phase_returned", "phase": phase, "remaining": len(left), "time": time.time()})
        if left:
            raise PendingTechnicalConditions(f"{len(left)} conditions await technical follow-up")


def save_usage(directory, go, point):
    try:
        meters = go.usage()
    except (OSError, http.client.HTTPException) as error:
        if not pairs.temporary_quota_error(error):
            raise
        pairs.record_scheduler_event(directory, {"event": "quota_observation_unavailable",
                                                 "point": point, "error": type(error).__name__,
                                                 "http_status": getattr(error, "code", None)})
    else:
        series.atomic_json(directory / f"go-usage-{point}.json", meters)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("plan", "preflight", "practice", "swe"))
    parser.add_argument("--slots", type=int, choices=(2, 4), default=2)
    args = parser.parse_args()
    if args.phase == "plan":
        print(f"Verified the original 64 runs; prepared {len(prepare()[0])} additional conditions")
    elif args.phase == "preflight":
        preflight(args.slots)
    else:
        run(args.phase, args.slots)
