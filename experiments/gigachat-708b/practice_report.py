"""Combine the audited December results and the additional independent repetitions."""

import argparse
from collections import Counter, defaultdict
import csv
import hashlib
from itertools import product
import json
from pathlib import Path
from statistics import median
import tarfile

import hosted_report as hosted
import verify_series as verifier
from attempt import native_id
from frontend.run import USAGE_FIELDS
from parallel_series import rerun_reason
from runner.score import final_message, score


ROOT = Path(__file__).resolve().parent
BASELINE = ROOT / "results/series-2026-12-06"
BASELINE_RUN = ROOT / ".work/series-20261206-live"
ATTEMPTS = ROOT / ".work/attempts"
MODELS = tuple(hosted.MODEL_NAMES)
AGENTS = ("pi", "opencode", "dsh")
PRACTICE_CASES = (("bi", "case-01"), ("bi", "case-02"), ("bi", "case-03"),
                  ("ticket_history", "ticket_history"), ("frontend", "frontend"))
SWE_CASES = ("teng-lin__notebooklm-py-826", "langchain-ai__deepagents-3866")
ASSESSMENTS = ("table_status", "memo_review", "history_passed", "regression_passed", "build",
               "functional_review", "frontend_checks_passed", "frontend_checks_failed",
               "frontend_checks_unverified", "swe_resolved")
MEASURES = ("duration_s", "elapsed_with_setup_s", "model_requests", "requests_with_usage", "input_tokens_total",
            "input_tokens_recorded", "cached_input_tokens_recorded", "output_tokens_recorded", "reasoning_tokens_recorded",
            "reasoning_usage_receipts", "cache_details_omitted", "gateway_queue_seconds", "gateway_queue_receipts",
            "cloud_admission_retries", "go_cost_usd_recorded", "go_list_cost_usd_recorded", "go_allowance_usd_recorded",
            "go_billing_receipts")
TECHNICAL = ("duration_s", "elapsed_with_setup_s", "model_requests", "input_tokens_total", "output_tokens_recorded",
             "go_cost_usd_recorded", "go_allowance_usd_recorded", "go_list_cost_usd_recorded", "go_billing_receipts")
FINAL = {"passed", "failed"}
PRESTART_HANDOFF = "prestart_handoff"
HANDOFF_MESSAGE = "Scheduled service handoff before sandbox creation"
AGENT_NAMES = {"pi": "Pi", "opencode": "OpenCode", "dsh": "DeepSeek Harness"}
CASE_NAMES = {"case-01": "Ошибка в отчёте", "case-02": "Реальное снижение поступлений",
              "case-03": "Неполная загрузка месяца", "ticket_history": "История изменений заявок",
              "frontend": "Панель сотрудника"}
CSV_COLUMNS = (*hosted.IDENTITY, "cohort", "outcome", "reason", "attempt_id", "archive_verified", "review_verified",
               "assisted", "functional_outcome", "autonomous_completion", *ASSESSMENTS, *MEASURES,
               "usage_complete", "input_counters_available", "timing_mode",
               "parallelism_observed", "agent_overlap_s", "image_match", "technical_episodes", "prestart_handoffs",
               *(f"technical_{name}" for name in TECHNICAL), "technical_usage_complete", "latest_episode_outcome")
HASH_FILES = {"session_sha256": "session.tar.gz", "model_trace_sha256": "model.raw.jsonl.gz",
              "compact_trace_sha256": "model.jsonl", "result_sha256": "result.json", "settings_sha256": "settings.json",
              "input_manifest_sha256": "input-manifest.json", "execution_sha256": "execution.json",
              "final_message_sha256": "final-message.txt", "reconciliation_sha256": "usage-reconciliation.json"}


def read(path):
    return json.loads(path.read_bytes())


def universe(historical=False):
    practical = ((model, family, case, agent, True, repeat)
                 for model, (family, case), agent, repeat in product(
                     MODELS, PRACTICE_CASES, AGENTS, range(1, 3) if historical else range(3, 11)))
    swe = ((model, "swe", case, "opencode", True, repeat)
           for model, case, repeat in product(MODELS, SWE_CASES, range(1, 2) if historical else range(2, 10)))
    return list(practical) + list(swe)


def scalar(value):
    if value in (None, ""):
        return None
    if value in ("True", "False"):
        return value == "True"
    try:
        return int(value)
    except ValueError:
        try:
            return float(value)
        except ValueError:
            return value


def archived_hashes(path, evidence):
    """Check the previously audited file hashes without changing historical results."""
    for field, name in HASH_FILES.items():
        if evidence.get(field) and verifier.sha(path / name) != evidence[field]:
            raise ValueError(f"Previously audited {name} differs: {path.name}")
    for name, digest in evidence.get("evaluation_receipts_sha256", {}).items():
        if Path(name).name != name or verifier.sha(path / name) != digest:
            raise ValueError(f"Previously audited evaluation receipt differs: {path.name}")
    if not evidence.get("session_sha256") or not evidence.get("model_trace_sha256"):
        raise ValueError(f"Missing historical raw archive or model trace: {path.name}")


def baseline_rows(directory, run, attempts=ATTEMPTS):
    directory, run = Path(directory), Path(run)
    audit_path, csv_path = run / "final-audit.json", directory / "measurements.csv"
    audit, provenance = read(audit_path), read(directory / "summary.json")["provenance"]
    csv_hash, ledger_hash = verifier.sha(csv_path), verifier.sha(run / "episodes.jsonl")
    if (not audit.get("final_complete") or audit.get("integrity_problems") or audit.get("evaluation_warnings")
            or csv_hash != provenance["exported_csv_sha256"] or audit["ledger_sha256"] != ledger_hash
            or provenance["series_sha256"]["episodes.jsonl"] != ledger_hash):
        raise ValueError("Historical CSV or final audit cannot be joined to the immutable ledger")
    cells = {hosted.key(row): row for row in audit["completed_conditions"]}
    evidence = {row["attempt"]: row for row in audit["attempts"]}
    expected = set(universe(historical=True))
    if set(cells) != expected or len(cells) != len(audit["completed_conditions"]):
        raise ValueError("Historical audit does not contain the expected 60 practical and four SWE conditions")
    rows, inputs, profiles = {}, {}, {}
    with csv_path.open(newline="", encoding="utf-8") as source:
        for raw in csv.DictReader(source):
            row = {key: scalar(value) for key, value in raw.items()}
            identity = hosted.key(row)
            final = cells.get(identity)
            if not final or identity in rows or final["model_outcome"] != row["outcome"]:
                raise ValueError("Historical CSV and audited outcome disagree")
            name = final["attempt"]
            if name.rsplit("-", 1)[-1] != raw["attempt_id"]:
                raise ValueError("Historical attempt ID differs from the audit")
            folder = Path(attempts) / name
            record = evidence[name]
            published = provenance["attempts"][raw["attempt_id"]]
            if any(record.get(field) != digest for field, digest in published.items()
                   if field.endswith("sha256")):
                raise ValueError("Historical artifact hashes differ between audit and publication")
            archived_hashes(folder, record)
            settings = read(folder / "settings.json")
            if hosted.key(settings) != identity:
                raise ValueError("Historical settings disagree with the audited identity")
            case = (row["family"], row["case_id"])
            frozen = {"manifest_sha256": record["input_manifest_sha256"], "task": settings["task"],
                      "image": settings["image"]}
            if case in inputs and inputs[case] != frozen:
                raise ValueError("Historical conditions use different inputs for one case")
            inputs[case] = frozen
            params = settings["provider_parameters"]
            if row["model"] in profiles and profiles[row["model"]] != params:
                raise ValueError("Historical provider settings differ")
            profiles[row["model"]] = params
            row.update(cohort="historical", attempt_id=name, archive_verified=True, review_verified=True,
                       image_match=True, reason=None, assisted=False, functional_outcome=row["outcome"], autonomous_completion=True)
            # Previous CSV carries historical technical tokens/time. Recover only
            # separately reported Go billing from the pinned technical episodes.
            technical = final.get("prior_technical_attempts", []) + final.get("prestart_attempts", [])
            go = []
            complete = True
            if row["model"] == MODELS[1]:
                for prior in technical:
                    prior_path, prior_record = Path(attempts) / prior, evidence[prior]
                    if not prior_record.get("model_trace_sha256"):
                        if read(prior_path / "result.json").get("model_requests", 0):
                            complete = False
                        continue
                    if verifier.sha(prior_path / "model.raw.jsonl.gz") != prior_record["model_trace_sha256"]:
                        raise ValueError("Historical technical model trace changed")
                    if verifier.sha(prior_path / "model.jsonl") != prior_record["compact_trace_sha256"]:
                        raise ValueError("Historical technical compact trace changed")
                    result = read(prior_path / "result.json")
                    values = hosted.provider_metrics(result, prior_path, [])
                    go.append(values)
                    complete &= values.get("go_billing_receipts", 0) == result.get("model_requests", 0)
            for field in TECHNICAL:
                if field.startswith("go_"):
                    row[f"technical_{field}"] = hosted.sum_known(value.get(field) for value in go)
            row["technical_usage_complete"] = complete if row["model"] == MODELS[1] and technical else None
            rows[identity] = row
    if set(rows) != expected:
        raise ValueError("Historical measurements omit audited conditions")
    return rows, inputs, profiles, {"baseline_csv_sha256": csv_hash, "baseline_ledger_sha256": ledger_hash,
                                   "baseline_audit_sha256": verifier.sha(audit_path)}


def ledger_rows(path, issues):
    if not path.is_file():
        return [], None
    payload = path.read_bytes()
    lines = payload.splitlines()
    if payload and not payload.endswith(b"\n"):
        issues.append("Unfinished ledger line; snapshot is provisional")
        lines = lines[:-1]
    output = []
    for number, line in enumerate(lines, 1):
        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError("Expected an object")
            hosted.key(row)
            output.append(row)
        except (ValueError, TypeError, KeyError):
            issues.append(f"Malformed ledger row {number}")
    return output, hashlib.sha256(payload).hexdigest()


def prestart_handoff(folder, run, row, settings, result, execution, measured):
    receipts = [run / name for name in ("scale-to-four.json", "cloud-pacing-handoff.json", "swe-deferral-handoff.json")]
    errors = (row.get("error"), result.get("error"), execution.get("error"))
    if not any(isinstance(error, str) and HANDOFF_MESSAGE in error for error in errors):
        return False
    absent = ("sandbox.json", "agent-start.json", "job.json", "session.json", "session.tar.gz",
              "model.jsonl", "model.raw.jsonl.gz")
    replacement = settings.get("replaces_technical_attempt")
    valid_kind = ((row.get("kind") == "fresh" and not replacement)
                  or (row.get("kind") == "technical_rerun" and replacement
                      and row.get("replaces_technical_attempt") == replacement))
    if (not any(receipt.is_file() and isinstance(read(receipt).get("action"), str) for receipt in receipts)
            or not all(isinstance(error, str) and HANDOFF_MESSAGE in error for error in errors)
            or not valid_kind or result.get("status") != "environment_error"
            or settings.get("parent") or execution.get("sandbox_id")
            or any(result.get(key) is not False for key in ("agent_started", "session_verified", "visible_final", "sandbox_retained"))
            or result.get("native_id") or result.get("duration_s") is not None
            or result.get("model_requests") != 0 or result.get("requests_with_usage") != 0
            or measured.get("model_requests") != 0 or measured.get("requests_with_usage") != 0
            or any((folder / name).exists() for name in absent)):
        raise ValueError("Handoff marker disagrees with the pre-sandbox execution evidence")
    return True


def verify_episode(row, run, inputs, profiles, previous, warnings, attempts=ATTEMPTS):
    folder = Path(row["attempt"]).resolve()
    if folder.parent != Path(attempts).resolve() or not folder.name.startswith("hosted-"):
        raise ValueError("Unexpected local attempt path")
    settings, result, execution = (read(folder / name) for name in ("settings.json", "result.json", "execution.json"))
    identity = hosted.key(row)
    if (hosted.key(settings) != identity or hosted.key(result) != identity
            or any(x.get("mode") != "live" or x.get("series") != run.name for x in (row, settings, result))):
        raise ValueError("Ledger and local attempt identity disagree")
    if result.get("attempt") != row["attempt"] or result.get("mode") != "live":
        raise ValueError("Result does not identify the recorded live attempt")
    frozen = inputs[row["family"], row["case_id"]]
    if (verifier.sha(folder / "input-manifest.json") != frozen["manifest_sha256"] or settings.get("task") != frozen["task"]
            or settings.get("provider_parameters") != profiles[row["model"]] or settings.get("image") != frozen["image"]):
        raise ValueError("Input manifest, prompt or provider parameters differ from historical conditions")
    kind = row.get("kind")
    if kind not in ("fresh", "technical_rerun", "resume"):
        raise ValueError("Unknown model episode disposition")
    parent = settings.get("parent")
    replaces = settings.get("replaces_technical_attempt")
    if kind == "technical_rerun" or replaces:
        if (not previous or previous[-1]["attempt"] != replaces or kind != "technical_rerun"
                or row.get("replaces_technical_attempt") != replaces or parent
                or previous[-1]["outcome"] not in ("technical", "integrity_error", PRESTART_HANDOFF)):
            raise ValueError("Technical restart has no matching prior technical attempt")
    elif kind == "resume" or parent:
        if not previous or previous[-1]["attempt"] != parent:
            raise ValueError("Continuation does not identify its previous native attempt")
    elif previous and any(r["outcome"] not in ("technical", PRESTART_HANDOFF)
                          or r.get("agent_started") or r.get("model_requests") for r in previous):
        raise ValueError("Repeated execution lacks an independent technical restart record")
    if not parent and settings.get("prompt_this_episode") != frozen["task"]:
        raise ValueError("Independent episode prompt differs from the frozen task")
    for field in ("status", "visible_final", "session_verified", "agent_started", "native_id", *USAGE_FIELDS):
        if field not in row or row[field] != result.get(field):
            raise ValueError(f"Native result differs from ledger: {field}")
    for field in ("status", "duration_s", "returncode", "sandbox_retained"):
        if execution.get(field) != result.get(field):
            raise ValueError(f"Execution receipt differs from result: {field}")
    measured = score(folder, write=False)
    expected_usage = result
    if (folder / "usage-reconciliation.json").is_file():
        from reconcile_usage import verify as verify_usage
        expected_usage = verify_usage(folder)["final_usage"]
    if any(measured.get(field) != expected_usage.get(field) for field in USAGE_FIELDS):
        raise ValueError("Recomputed provider usage differs from the recorded snapshot")
    final_text = (folder / "final-message.txt").read_text()
    if final_text != final_message(folder, row["agent"]) or bool(final_text.strip()) != row["visible_final"]:
        raise ValueError("Final answer does not match the native session log")
    if native_id(folder, row["agent"]) != row["native_id"]:
        raise ValueError("Native session ID differs from its log")
    if prestart_handoff(folder, run, row, settings, result, execution, measured):
        return {**hosted.zero_prestart_tokens(row), "outcome": PRESTART_HANDOFF, "reason": HANDOFF_MESSAGE,
                "archive_verified": False, "review_verified": False, "image_match": True,
                "elapsed_with_setup_s": execution.get("elapsed_with_setup_s")}
    evidence, native = {}, False
    if row["session_verified"]:
        receipt = read(folder / "session.json")
        digest = verifier.sha(folder / "session.tar.gz")
        if digest != receipt["sha256"]:
            raise ValueError("Native session archive checksum differs")
        evidence = {"session_sha256": digest, "workspace_sources_sha256": verifier.archive_details(folder, receipt)}
        native = any(name.startswith("./state/") and ("/sessions/" in name and not name.endswith(".lock")
                     or name.endswith("/opencode.db")) for name in receipt["files"])
    trace = {}
    if (folder / "model.raw.jsonl.gz").is_file():
        trace = verifier.trace_details(folder, row["model"], offline_swe_tools=row["family"] == "swe")
    elif row["model_requests"]:
        raise ValueError("Recorded model requests have no raw provider trace")
    if row["family"] == "swe" and settings.get("swe_websearch") is not False:
        raise ValueError("SWE attempt is not the frozen offline maintenance configuration")
    enriched = hosted.enrich({**row, **expected_usage, "kind": kind, "attempt": row["attempt"]}, run, warnings)
    reason = rerun_reason(enriched)
    outcome = "technical"
    acceptance = None
    if (not reason and hosted.terminal(enriched) and row["session_verified"] and native and row.get("native_id")
            and not result.get("sandbox_retained") and row["model_requests"] and trace
            and not trace.get("requests_without_finish") and not trace.get("finishes_without_request")):
        if row["family"] == "swe":
            acceptance = verifier.remaining_evaluation(enriched, folder, evidence)
        else:
            from practice_assessment import inspect_attempt
            review = inspect_attempt(folder)
            pending = [item for item in review["pending"] if not item.startswith("Optional supplemental")]
            acceptance = "; ".join(pending) if pending else None
        verdict = hosted.evaluation(enriched)
        if acceptance or verdict not in FINAL:
            outcome = "review_pending"
            reason = acceptance or "Independent assessment pending"
        else:
            outcome = "failed" if row["family"] == "bi" and enriched.get("memo_review") in ("failed", "missing") else verdict
    else:
        reason = reason or "No clean terminal session or complete native archive/trace"
    enriched.update(outcome=outcome, reason=reason, archive_verified=bool(evidence),
                    review_verified=outcome in FINAL, image_match=settings.get("image") == frozen["image"],
                    assisted=False, functional_outcome=outcome if outcome in FINAL else None,
                    autonomous_completion=True if outcome in FINAL else None)
    if (folder / "operator-assistance.json").exists() or (folder / "operator-evidence").exists():
        from practice_operator import verify as verify_assistance
        if outcome not in FINAL or not evidence:
            raise ValueError("Assisted condition lacks an independently accepted native artifact")
        assistance = verify_assistance(folder, settings, result, execution, evidence)
        if assistance["functional_outcome"] != outcome:
            raise ValueError("Independent functional outcome differs from the verified artifact")
        enriched.update(assistance)
    return enriched


def summarize_cell(identity, episodes, in_flight=None):
    handoffs = sum(row.get("outcome") == PRESTART_HANDOFF for row in episodes)
    recorded = [row for row in episodes if row.get("outcome") != PRESTART_HANDOFF]
    cell = {**dict(zip(hosted.IDENTITY, identity)), "cohort": "additional", "prestart_handoffs": handoffs}
    if not recorded:
        return {**cell, "outcome": in_flight or "not_run", "technical_episodes": 0,
                "latest_episode_outcome": PRESTART_HANDOFF if handoffs else None}
    good = [row for row in recorded if row.get("outcome") in FINAL]
    latest = recorded[-1]
    if len(good) > 1 or (good and (latest is not good[0] or in_flight)):
        return {**cell, "outcome": "integrity_error",
                "reason": "More than one or a superseded accepted outcome", "attempt_id": Path(latest['attempt']).name}
    technical = [row for row in recorded if row.get("outcome") == "technical"]
    row = {**cell, "outcome": latest["outcome"],
           "reason": latest.get("reason"), "attempt_id": Path(latest["attempt"]).name,
           "archive_verified": latest.get("archive_verified"), "review_verified": latest.get("review_verified"),
           "image_match": latest.get("image_match"), "technical_episodes": len(technical),
           "latest_episode_outcome": latest["outcome"], "assisted": latest.get("assisted"),
           "functional_outcome": latest.get("functional_outcome"), "autonomous_completion": latest.get("autonomous_completion")}
    for field in (*ASSESSMENTS, *MEASURES, "usage_complete", "input_counters_available", "parallelism_observed",
                  "timing_mode", "agent_overlap_s"):
        row[field] = latest.get(field)
    for field in TECHNICAL:
        row[f"technical_{field}"] = hosted.sum_known(a.get(field) for a in technical)
    row["technical_usage_complete"] = all(a.get("usage_complete") is True or not a.get("model_requests") for a in technical) if technical else None
    if in_flight and not good:
        row["outcome"] = in_flight
    return row


def make_report(run, baseline=BASELINE, baseline_run=BASELINE_RUN, *, attempts=ATTEMPTS):
    run, attempts = Path(run).resolve(), Path(attempts)
    historical, inputs, profiles, provenance = baseline_rows(baseline, baseline_run, attempts)
    issues, warnings, groups, episodes = [], [], defaultdict(list), []
    practice_issues, practice_warnings = [], []
    planned = universe()
    plan = hosted.plan_rows(run, None)
    plan_ok = len(plan) == len(planned) and {hosted.key(row) for row in plan} == set(planned)
    if not plan_ok:
        issues.append("Additional plan does not contain the exact 240 practical and 32 SWE conditions")
    baseline_manifest = run / "baseline.json"
    baseline_frozen = baseline_manifest.is_file()
    if baseline_frozen:
        frozen = read(baseline_manifest)
        expected_prompts = {case: hashlib.sha256(item["task"].encode()).hexdigest() for (_, case), item in inputs.items()}
        baseline_frozen = (frozen.get("csv_sha256") == provenance["baseline_csv_sha256"]
                           and frozen.get("audit_sha256") == provenance["baseline_audit_sha256"]
                           and frozen.get("practice") == 60 and frozen.get("swe") == 4
                           and frozen.get("input_sha256") == expected_prompts and frozen.get("same_inputs_as_baseline") is True)
        provenance["baseline_manifest_sha256"] = verifier.sha(baseline_manifest)
    if not baseline_frozen:
        issues.append("The campaign lacks its matching frozen baseline receipt")
    entries, provenance["ledger_sha256"] = ledger_rows(run / "episodes.jsonl", issues)
    provenance["plan_sha256"] = verifier.sha(run / "plan.json") if (run / "plan.json").is_file() else None
    practice_issues.extend(issues)
    valid_keys, seen = set(planned), set()
    for row in entries:
        identity = hosted.key(row)
        if identity not in valid_keys or not row.get("attempt"):
            issues.append("Ledger contains an out-of-plan or missing attempt")
            practice_issues.append(issues[-1])
            continue
        path = Path(row["attempt"]).resolve()
        if path in seen:
            issues.append(f"Duplicate ledger attempt {path.name}")
            if row["family"] != "swe":
                practice_issues.append(issues[-1])
            groups[identity].append({**row, "outcome": "integrity_error", "reason": "Duplicate ledger attempt"})
            continue
        seen.add(path)
        local_warnings = []
        try:
            checked = verify_episode(row, run, inputs, profiles, groups[identity], local_warnings, attempts)
        except (OSError, ValueError, KeyError, TypeError, tarfile.TarError) as error:
            checked = {**dict(zip(hosted.IDENTITY, identity)), "attempt": row["attempt"], "outcome": "integrity_error",
                       "reason": f"{type(error).__name__}: {error}"}
            issues.append(f"{path.name}: {checked['reason']}")
            if row["family"] != "swe":
                practice_issues.append(issues[-1])
        warnings.extend(local_warnings)
        if row["family"] != "swe":
            practice_warnings.extend(local_warnings)
        groups[identity].append(checked)
        episodes.append(checked)
    hosted.mark_parallelism([row for row in episodes if row.get("outcome") != "integrity_error"])
    in_flight = {}
    for path in attempts.glob("hosted-*/settings.json"):
        try:
            settings = read(path)
            if settings.get("series") == run.name and settings.get("mode") == "live" and path.parent.resolve() not in seen:
                identity = hosted.key(settings)
                if identity in valid_keys:
                    state = ("awaiting_ledger" if (path.parent / "result.json").is_file() else
                             "running" if (path.parent / "agent-start.json").is_file() else "dispatched")
                    if identity in in_flight:
                        issues.append("Multiple unrecorded attempts for one condition")
                        if identity[1] != "swe":
                            practice_issues.append(issues[-1])
                    in_flight[identity] = state
        except (OSError, ValueError, KeyError):
            continue
    rows = [historical[key] for key in universe(historical=True)] + [summarize_cell(key, groups[key], in_flight.get(key)) for key in planned]
    practice = [row for row in rows if row["family"] != "swe"]
    swe = [row for row in rows if row["family"] == "swe"]
    practice_complete = (plan_ok and baseline_frozen and len(practice) == 300 and all(row["outcome"] in FINAL for row in practice)
                         and not practice_issues and not practice_warnings)
    return {"rows": rows, "episodes": episodes, "issues": issues, "warnings": warnings, "provenance": provenance,
            "practice_complete": practice_complete, "practice": panel(practice), "swe": panel(swe)}


def panel(rows):
    billing_fields = tuple(field for field in MEASURES if field.startswith("go_"))
    def group(values):
        accepted = [row for row in values if row["outcome"] in FINAL]
        autonomous = [row for row in accepted if row.get("assisted") is not True]
        pending = [row for row in values if row.get("latest_episode_outcome") == "review_pending"]
        result = {"planned": len(values), "outcomes": dict(Counter(row["outcome"] for row in values)), "evaluated": len(accepted)}
        result.update(assisted=sum(row.get("assisted") is True for row in accepted),
                      functional_passed=sum((row.get("functional_outcome") or row["outcome"]) == "passed" for row in accepted),
                      autonomous_completed=sum(row.get("autonomous_completion", True) is True for row in accepted),
                      autonomous_metrics={}, assisted_metrics_included={})
        for field, complete in (("duration_s", None), ("input_tokens_total", "input_counters_available"),
                                ("output_tokens_recorded", "usage_complete")):
            numbers = [value for row in accepted if (not complete or row.get(complete) is True)
                       and (value := hosted.number(row.get(field))) is not None]
            result[field] = {"median": median(numbers) if numbers else None, "included": len(numbers)}
            independent = [value for row in autonomous if (not complete or row.get(complete) is True)
                           and (value := hosted.number(row.get(field))) is not None]
            result["autonomous_metrics"][field] = {"median": median(independent) if independent else None, "included": len(independent)}
            result["assisted_metrics_included"][field] = len(numbers) - len(independent)
        result["go_billing"] = {field: hosted.sum_known(row.get(field) for row in accepted) for field in billing_fields}
        result["pending_go_billing"] = {field: hosted.sum_known(row.get(field) for row in pending) for field in billing_fields}
        result["technical_go_billing"] = {field: hosted.sum_known(row.get("technical_" + field) for row in values) for field in billing_fields}
        result["all_known_go_billing"] = {field: hosted.sum_known(result[part][field] for part in
             ("go_billing", "pending_go_billing", "technical_go_billing")) for field in billing_fields}
        result["timing_modes"] = dict(Counter(str(row.get("timing_mode") or "unknown") for row in accepted))
        result["technical_episodes"] = sum(row.get("technical_episodes") or 0 for row in values)
        result["prestart_handoffs"] = sum(row.get("prestart_handoffs") or 0 for row in values)
        return result
    pairs = defaultdict(set)
    for row in rows:
        if row["outcome"] in FINAL:
            pairs[tuple(row[key] for key in hosted.IDENTITY if key != "model")].add(row["model"])
    return {"planned": len(rows), "evaluated": sum(row["outcome"] in FINAL for row in rows),
            "paired_evaluated": sum(models == set(MODELS) for models in pairs.values()),
            "models": {model: group([row for row in rows if row["model"] == model]) for model in MODELS},
            "conditions": [{"family": family, "case_id": case, "agent": agent, "model": model,
                            **group([row for row in rows if (row["family"], row["case_id"], row["agent"], row["model"]) == (family, case, agent, model)])}
                           for family, case, agent, model in dict.fromkeys((r["family"], r["case_id"], r["agent"], r["model"]) for r in rows)]}


def practice_ready(run, baseline=BASELINE, baseline_run=BASELINE_RUN, *, attempts=ATTEMPTS):
    """Read-only SWE admission gate. Historical SWE results never affect the practical count."""
    return make_report(run, baseline, baseline_run, attempts=attempts)["practice_complete"]


def assistance_notes(rows):
    lines = []
    if not any(row.get("assisted") is True for row in rows):
        return lines
    lines += ["", "### Операторская помощь", "",
              "Функциональная приёмка и самостоятельность завершения учитываются раздельно."]
    for row in rows:
        if row.get("assisted") is not True:
            continue
        names = (hosted.MODEL_NAMES[row["model"]], AGENT_NAMES.get(row["agent"], row["agent"]),
                 CASE_NAMES.get(row["case_id"], row["case_id"]))
        lines += ["", f"{' · '.join(names)}, повтор № {row['repeat']}. Функциональная проверка пройдена. "
                  f"Самостоятельность не подтверждена, поскольку {row['reason']}. "
                  "Сохранённый проект до и после помощи совпадает. Независимый повтор тестов в изолированной сети с рабочим localhost подтвердил результат. "
                  "Первый диагностический replay с недоступным loopback исключён из оценки.",
                  f"За весь сеанс с вмешательством зафиксировано {hosted.amount(row.get('duration_s'))} с, "
                  f"{hosted.amount(row.get('model_requests'))} запросов, {hosted.amount(row.get('input_tokens_total'))} входных токенов с кешем "
                  f"и {hosted.amount(row.get('output_tokens_recorded'))} выходных токенов."]
    lines += ["", "Основные медианы затрат включают полный сеанс с вмешательством. "
              "В summary.json дополнительно приведены медианы без таких сеансов с числом вошедших измерений.", ""]
    return lines


def render(data):
    lines = ["# Повторное сравнение GigaChat 708B и DeepSeek V4.1 Flash", "",
             "В каждой практической ячейке запланировано десять повторов. Исторические повторы 1–2 "
             "взяты из проверенного декабрьского экспорта. Повторы 3–10 записываются отдельно. "
             "SWE содержит две прежние задачи, по девять повторов на модель в OpenCode.", ""]
    for title, key in (("Практика", "practice"), ("SWE-rebench", "swe")):
        section = data[key]
        lines += [f"## {title}", "", f"Оценены {section['evaluated']} из {section['planned']} условий. "
                  f"Обе модели оценены в {section['paired_evaluated']} совпадающих парах.", "",
                  "| Модель | Самостоятельно успешно | Функционально успешно | Оценено | План | С помощью | Не начаты | В работе / приёмке | Технические условия | Технические эпизоды | Остановки до старта | Медиана, с | Вход с кешем | Выход |",
                  "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
        for model, values in section["models"].items():
            measured = []
            for field in ("duration_s", "input_tokens_total", "output_tokens_recorded"):
                item = values[field]
                measured.append("—" if item["median"] is None else f"{hosted.amount(item['median'])} ({item['included']})")
            states = values["outcomes"]
            pending = sum(states.get(state, 0) for state in ("dispatched", "running", "awaiting_ledger", "review_pending"))
            technical = states.get("technical", 0) + states.get("integrity_error", 0)
            lines.append(f"| {hosted.MODEL_NAMES[model]} | {states.get('passed', 0)} | {values['functional_passed']} | "
                         f"{values['evaluated']} | {values['planned']} | {values['assisted']} | "
                         f"{states.get('not_run', 0)} | {pending} | {technical} | {values['technical_episodes']} | "
                         f"{values['prestart_handoffs']} | {' | '.join(measured)} |")
        lines += ["", "| Задача | Оболочка | Модель | Самостоятельно успешно | Оценено | План |", "| --- | --- | --- | ---: | ---: | ---: |"]
        for values in section["conditions"]:
            case = CASE_NAMES.get(values["case_id"], values["case_id"])
            agent = AGENT_NAMES.get(values["agent"], values["agent"])
            lines.append(f"| {case} | {agent} | {hosted.MODEL_NAMES[values['model']]} | "
                         f"{values['outcomes'].get('passed', 0)} | {values['evaluated']} | {values['planned']} |")
        go = section["models"][MODELS[1]]
        for label, field in (("Итоговые оценки", "go_billing"), ("Ожидают приёмки", "pending_go_billing"),
                             ("Технические эпизоды", "technical_go_billing"), ("Всего известные расходы", "all_known_go_billing")):
            values = go[field]
            fmt = lambda value: "—" if value is None else f"${value:.6f}"
            lines += ["", f"{label}, OpenCode Go — списание {fmt(values.get('go_cost_usd_recorded'))}, "
                      f"квота {fmt(values.get('go_allowance_usd_recorded'))}, "
                      f"квитанций со стоимостью {hosted.amount(values.get('go_billing_receipts'))}."]
        section_rows = [row for row in data["rows"] if (row["family"] == "swe") == (key == "swe")]
        lines.extend(assistance_notes(section_rows))
        lines.append("")
    lines += ["В скобках указано число измерений медианы. Токены входят в медиану при наличии полных счётчиков. "
              "Вход с кешем нормализован согласно прежнему отчёту. Незавершённые и технические результаты не входят в оценки. "
              "Остановки диспетчера до создания песочницы учитываются отдельно. В них агент и API модели не запускались. "
              "Суммы расходов Go ограничены доступными квитанциями API, включая техническую историю. "
              "Время работы агентов включает ожидание API, частично перекрывается при параллельном исполнении. "
              "Условия замеров, история технических попыток и полнота измерений доступны в CSV. Визуальное оформление фронтенда оценивает автор.", "",
              f"Допуск SWE по практике — {'подтверждён' if data['practice_complete'] else 'ожидается'}. "
              f"Замечаний целостности {len(data['issues'])}, предупреждений {len(data['warnings'])}.", "",
              "[Все условия](measurements.csv) · [Новые эпизоды](episodes.csv) · [Сводка](summary.json)", ""]
    return "\n".join(lines)


def write_report(run, output=None, baseline=BASELINE, baseline_run=BASELINE_RUN, *, attempts=ATTEMPTS):
    run = Path(run)
    output = Path(output) if output is not None else run / "report"
    data = make_report(run, baseline, baseline_run, attempts=attempts)
    output.mkdir(parents=True, exist_ok=True)
    def save_csv(path, columns, rows):
        def produce(stream):
            writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        hosted.atomic(path, produce)
    save_csv(output / "measurements.csv", CSV_COLUMNS, data["rows"])
    save_csv(output / "episodes.csv", (*hosted.IDENTITY, "attempt", "kind", "outcome", "reason", "archive_verified",
                                      "review_verified", "assisted", "functional_outcome", "autonomous_completion",
                                      *MEASURES, "usage_complete", "input_counters_available"), data["episodes"])
    summary = {key: value for key, value in data.items() if key not in ("rows", "episodes")}
    summary["provenance"].update(measurements_sha256=verifier.sha(output / "measurements.csv"),
                                 episodes_sha256=verifier.sha(output / "episodes.csv"))
    hosted.atomic(output / "summary.json", lambda stream: stream.write(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False) + "\n"))
    hosted.atomic(output / "README.md", lambda stream: stream.write(render(data)))
    return data


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--require-practice-complete", action="store_true")
    args = parser.parse_args()
    data = write_report(args.run, args.output)
    print(json.dumps({"practice_complete": data["practice_complete"], "practice_evaluated": data["practice"]["evaluated"],
                      "swe_evaluated": data["swe"]["evaluated"], "issues": len(data["issues"])}))
    raise SystemExit(1 if args.require_practice_complete and not data["practice_complete"] else 0)
