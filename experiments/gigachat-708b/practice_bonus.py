"""Use the measured remainder of the Go allowance for separate, complete comparison rounds."""

import argparse
from collections import defaultdict
from datetime import datetime
import http.client
import json
import math
from pathlib import Path
import shutil
import time

import practice_ten as primary
from practice_extra_report import extra_report, round_plan
from practice_report import make_report
from hosted_report import IDENTITY


def subscriptions(directories):
    """Observe meter movement in the same reset window, including technical spend."""
    windows = defaultdict(list)
    seen = set()
    for folder in directories:
        ledger = folder / "episodes.jsonl"
        if not ledger.is_file():
            continue
        for line in ledger.read_text().splitlines():
            row = json.loads(line)
            path = row.get("attempt")
            if row["model"] != primary.series.DEEPSEEK or not path or path in seen:
                continue
            seen.add(path)
            trace = Path(path) / "model.jsonl"
            if not trace.is_file():
                continue
            for record in map(json.loads, trace.read_text().splitlines()):
                usage = record.get("usage") or {}
                if record.get("event") != "finish" or not usage:
                    continue
                bill = usage.get("opencode") or {}
                if bill.get("billing_source") != "go" or usage.get("cost") != 0:
                    raise ValueError(f"Go subscription billing cannot be confirmed: {trace.parent.name}")
                allowance = bill.get("allowance")
                if not isinstance(allowance, (float, int)) or not math.isfinite(allowance) or allowance < 0:
                    raise ValueError(f"Unknown Go allowance on a provider receipt: {trace.parent.name}")
                for period, meter in (record.get("quota_before") or {}).items():
                    windows[period, meter["resetsAt"]].append((meter["percent"], allowance))
    per_dollar = defaultdict(list)
    for (period, _), samples in windows.items():
        percents = [x for x, _ in samples]
        change = max(percents) - min(percents)
        allowance = sum(x for _, x in samples)
        if change > 0 and allowance > 0:
            # Meters report integer percentages. One percentage point covers rounding.
            per_dollar[period].append((change + 1) / allowance)
    return {period: max(values) for period, values in per_dollar.items()}


def estimate(rows, phase):
    by_condition = defaultdict(list)
    for row in rows:
        if row["model"] != primary.series.DEEPSEEK or row["outcome"] not in ("passed", "failed"):
            continue
        price = row.get("go_allowance_usd_recorded")
        if isinstance(price, (float, int)) and price >= 0:
            by_condition[row["family"], row["case_id"], row["agent"]].append(price)
    # Use the largest observed allowance for each distinct condition, including unsuccessful answers.
    practical = [max(costs) for (family, _, _), costs in by_condition.items() if family != "swe"]
    swe = [max(costs) for (family, _, _), costs in by_condition.items() if family == "swe"]
    if len(practical) != 15 or len(swe) != 2:
        raise ValueError("Measured allowance is missing for a comparison condition")
    if phase == "practice":
        return sum(practical), 0.0 if primary.swe_deferred() else 8 * sum(swe)
    return sum(swe), 0.0


def storage_estimate(rows, phase):
    """Budget optional archives using the largest saved result for each condition."""
    attempts = {path.name.rsplit("-", 1)[-1]: path for path in (primary.WORK / "attempts").glob("hosted-*")}
    sizes = defaultdict(list)
    for row in rows:
        if row["outcome"] not in ("passed", "failed"):
            continue
        identity = row.get("attempt_id")
        path = attempts.get(str(identity).rsplit("-", 1)[-1])
        if not path:
            raise ValueError("An assessed attempt is missing from storage")
        size = sum(file.stat().st_size for file in path.rglob("*") if file.is_file())
        sizes[row["family"], row["case_id"], row["agent"], row["model"]].append(size)
    practical = [max(amounts) for (family, _, _, _), amounts in sizes.items() if family != "swe"]
    swe = [max(amounts) for (family, _, _, _), amounts in sizes.items() if family == "swe"]
    if len(practical) != 30 or len(swe) != 4:
        raise ValueError("The archive estimate needs all practical and SWE conditions")
    round_bytes = sum(practical) if phase == "practice" else sum(swe)
    swe_reserve = 8 * sum(swe) if phase == "practice" and not primary.swe_deferred() else 0
    reserve = primary.pairs.ARCHIVE_RESERVE_BYTES
    return {"round_archive_bytes": round_bytes, "mandatory_swe_archive_bytes": swe_reserve,
            "archive_reserve_bytes": reserve, "free_bytes": shutil.disk_usage(primary.WORK).free,
            "required_bytes": round_bytes + swe_reserve + reserve}


def decide(phase, meters, factors, next_cost, reserved, epoch, now):
    required = next_cost + reserved
    available = {name: 100 - meter["percent"] for name, meter in meters.items()}
    estimate_percent = {name: required * factors[name] for name in available if name in factors}
    if now >= epoch:
        why = "the allowance window observed at the first optional decision has elapsed"
    elif primary.series.quota_blocked(meters):
        why = "the provider reports an exhausted allowance"
    elif set(estimate_percent) != {"rolling", "weekly", "monthly"}:
        why = "the receipts do not establish the movement of each allowance meter"
    elif any(estimate_percent[name] >= available[name] for name in available):
        why = "the remaining allowance is insufficient for the full round and reserved comparisons"
    else:
        why = None
    return {"phase": phase, "time": now, "accepted": why is None, "reason": why, "window_end": epoch,
            "meters": meters, "remaining_percent": available, "estimated_required_percent": estimate_percent,
            "estimated_round_allowance_usd": next_cost, "reserved_swe_allowance_usd": reserved,
            "estimated_percent_per_allowance_dollar": factors}


def live_choice(phase, client, cloud, epoch_path, previous, rows):
    """Retry read-only observations, then settle the optional stage using available evidence."""
    for retry in range(3):
        try:
            meters = client.usage()
            with cloud.open(cloud.provider.catalog_url) as response:
                catalog = json.load(response)["data"]
            route = next(model for model in catalog if model["id"] == primary.attempt.MODELS[0])
            break
        except (OSError, http.client.HTTPException, KeyError, ValueError, StopIteration) as error:
            if retry == 2:
                return {"phase": phase, "time": time.time(), "accepted": False,
                        "reason": "Could not verify the current subscription meters or Cloud tariff",
                        "observation_error": type(error).__name__}
            time.sleep(2 ** retry)
    now = time.time()
    if not epoch_path.exists():
        end = datetime.fromisoformat(meters["rolling"]["resetsAt"].replace("Z", "+00:00")).timestamp()
        primary.frozen(epoch_path, {"window_end": end, "opened": now})
    try:
        factors = subscriptions([primary.BASE, primary.RUN, *previous])
        cost, reserve = estimate(rows, phase)
    except ValueError as error:
        return {"phase": phase, "time": now, "accepted": False, "meters": meters, "reason": str(error)}
    choice = decide(phase, meters, factors, cost, reserve, primary.read(epoch_path)["window_end"], now)
    tariff = route.get("metadata") or {}
    choice["cloud_tariff"] = {field: tariff.get(field) for field in ("prompt_tokens_cost", "generated_tokens_cost")}
    if any(value != 0 for value in choice["cloud_tariff"].values()):
        choice.update(accepted=False, reason="The original zero-token tariff is no longer confirmed for Cloud")
    if choice["accepted"]:
        try:
            capacity = storage_estimate(rows, phase)
        except (OSError, ValueError) as error:
            choice.update(accepted=False, reason=str(error))
        else:
            choice["storage"] = capacity
            if capacity["free_bytes"] < capacity["required_bytes"]:
                choice.update(accepted=False, reason="Available storage cannot cover the optional round and remaining mandatory archives")
    return choice


def additional(phase, slots):
    if primary.extra_stopped():
        return {"phase": phase, "accepted": False, "reason": "Additional rounds cancelled by the user"}
    _, verified = primary.prepare()
    data = make_report(primary.RUN)
    if not data["practice_complete"] or (phase == "swe" and
            (data["swe"]["evaluated"] != 36 or data["issues"] or data["warnings"])):
        raise RuntimeError("The mandatory phase still needs its scores and evidence")
    decision_dir = primary.RUN / "extra"
    decision_dir.mkdir(mode=0o700, exist_ok=True)
    closed = decision_dir / (phase + "-closed.json")
    if closed.exists():
        return primary.read(closed)
    if phase == "practice":
        events = primary.RUN / "scheduler-events.jsonl"
        if any(e.get("event") == "phase_started" and e.get("phase") == "swe"
               for e in map(json.loads, events.read_text().splitlines())):
            raise RuntimeError("SWE has started; the practical phase is closed")
    keys = primary.series.credentials(primary.SECRET)
    client = primary.series.HostedClient(primary.series.DEEPSEEK, keys["go"])
    cloud = primary.series.HostedClient(primary.attempt.MODELS[0], keys["cloud"])
    epoch_path = decision_dir / (phase + "-window.json")
    number = 11 if phase == "practice" else 10
    previous = []
    measured = list(data["rows"])
    if phase == "swe":
        for item in sorted(decision_dir.glob("practice-extra-r*-accepted.json")):
            finished = primary.WORK / item.name.removesuffix("-accepted.json")
            evidence = extra_report(finished)
            if not evidence["ready"]:
                raise RuntimeError(f"Previously accepted practice round needs verification: {finished.name}")
            measured.extend(evidence["rows"])
            previous.append(finished)
    while True:
        name = f"{phase}-extra-r{number}"
        folder = primary.WORK / name
        if folder.is_dir() and (folder / "plan.json").exists():
            recorded = extra_report(folder)
            if recorded["ready"]:
                previous.append(folder)
                measured.extend(recorded["rows"])
                number += 1
                continue
            if recorded["issues"] or recorded["warnings"]:
                raise RuntimeError(f"Optional round audit requires diagnosis: {name}")
            if not any(r["outcome"] in ("not_run", "technical", "awaiting_ledger") for r in recorded["rows"]):
                return {"phase": phase, "awaiting_review": name, "evaluated": recorded["evaluated"],
                        "planned": len(recorded["rows"])}
        accepted = decision_dir / (name + "-accepted.json")
        if not accepted.exists():
            choice = live_choice(phase, client, cloud, epoch_path, previous, measured)
            primary.series.atomic_json(decision_dir / (name + "-decision.json"), choice)
            if not choice["accepted"]:
                primary.frozen(closed, choice)
                return choice
            primary.frozen(accepted, choice)
        folder.mkdir(mode=0o700, exist_ok=True)
        _, _, identities = round_plan(name)
        rows = [dict(zip(IDENTITY, key, strict=True)) for key in identities]
        primary.frozen(folder / "plan.json", rows)
        primary.frozen(folder / "provider-profiles.json", primary.read(primary.RUN / "provider-profiles.json"))
        primary.execute(folder, rows, verified, phase, slots)
        result = extra_report(folder)
        if not result["ready"]:
            return {"phase": phase, "awaiting_review": name, "evaluated": result["evaluated"], "planned": len(rows)}
        previous.append(folder)
        measured.extend(result["rows"])
        number += 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("practice", "swe"))
    parser.add_argument("--slots", choices=(2, 4), type=int, default=2)
    args = parser.parse_args()
    print(json.dumps(additional(args.phase, args.slots), ensure_ascii=False))
