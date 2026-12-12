"""Verify that the ledger points to the exact saved agent sessions and model traces."""

import argparse
from collections import Counter, defaultdict
import gzip
import hashlib
import json
from pathlib import Path, PurePosixPath
import sys
import tarfile

import hosted_report as report


ROOT = Path(__file__).resolve().parent
EXPECTED = {"bi": 36, "ticket_history": 12, "frontend": 12, "swe": 4}


def read(path):
    return json.loads(path.read_bytes())


def rows(path):
    with path.open(encoding="utf-8") as file:
        return [json.loads(line) for line in file if line.strip()]


def sha(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def verify(run):
    attempts = (ROOT / ".work/attempts").resolve()
    entries = rows(run / "episodes.jsonl")
    checked = []
    for row in entries:
        target = row.get("attempt")
        if not target:
            continue
        path = Path(target).resolve()
        if path.parent != attempts or not path.name.startswith("hosted-"):
            raise ValueError(f"Unexpected episode directory: {path.name}")
        settings = read(path / "settings.json")
        if any(settings[k] != row[k] for k in ("model", "agent", "family", "case_id", "reasoning", "repeat")):
            raise ValueError(f"Episode settings disagree with its ledger entry: {path.name}")
        result = {"attempt": path.name}
        if row.get("session_verified"):
            result["session_sha256"] = sha(path / "session.tar.gz")
            if result["session_sha256"] != read(path / "session.json")["sha256"]:
                raise ValueError(f"Session archive hash mismatch: {path.name}")
        raw = path / "model.raw.jsonl.gz"
        if raw.is_file():
            with gzip.open(raw, "rt", encoding="utf-8") as file:
                trace = Counter((event["event"], event["id"]) for event in map(json.loads, file))
            audit = Counter((event["event"], event["id"]) for event in rows(path / "model.jsonl"))
            if trace != audit:
                raise ValueError(f"Compact and raw traces disagree: {path.name}")
            result["model_trace_sha256"] = sha(raw)
            result["model_receipts"] = sum(count for (event, _), count in trace.items() if event == "finish")
        checked.append(result)
    if len({r["attempt"] for r in checked}) != len(checked):
        raise ValueError("An episode appears twice in the ledger")
    return {"ledger_sha256": sha(run / "episodes.jsonl"), "records": len(entries),
            "archives_verified": sum("session_sha256" in i for i in checked),
            "model_traces_verified": sum("model_trace_sha256" in i for i in checked), "attempts": checked}


def archive_details(path, receipt):
    """Hash the actual workspace members without extracting or executing them."""
    sources = {}
    names = []
    with tarfile.open(path / "session.tar.gz", "r|gz") as archive:
        for member in archive:
            if not member.isfile():
                continue
            names.append(member.name)
            name = PurePosixPath(member.name)
            if name.is_absolute() or ".." in name.parts or not name.parts:
                raise ValueError("Invalid archive member path")
            if name.parts[0] == ".studio-episode" and name.name in ("stdout.log", "stderr.log", "done.json", "started.json", "launcher.log"):
                if (path / name.name).is_file():
                    with archive.extractfile(member) as content:
                        if sha(path / name.name) != hashlib.file_digest(content, "sha256").hexdigest():
                            raise ValueError("Host and archived CLI log disagree")
            if name.parts[0] in ("state", ".studio-episode", ".evaluation", ".git", "node_modules"):
                continue
            with archive.extractfile(member) as content:
                sources[str(name)] = hashlib.file_digest(content, "sha256").hexdigest()
    if Counter(names) != Counter(receipt["files"]) or len(names) != len(set(names)):
        raise ValueError("Archive member list does not match its receipt or contains duplicate files")
    if receipt["bytes"] != (path / "session.tar.gz").stat().st_size:
        raise ValueError("Archive byte count does not match its receipt")
    return sources


def trace_details(path, model, *, offline_swe_tools=False):
    """Verify compact receipts against raw provider records and identify absent counters."""
    from hosted_gateway import summarize

    # Reconstruct provider receipts from the saved wire response as well as checking
    # the two copies of receipt metadata. No provider is contacted.
    compact = rows(path / "model.jsonl")
    audit = {(e["event"], e["id"]): e for e in compact}
    if len(audit) != len(compact):
        raise ValueError("Duplicate events in compact trace")
    remaining = set(audit)
    admission_file = path / "cloud-admission.jsonl"
    admission = defaultdict(list)
    if admission_file.exists():
        for item in rows(admission_file):
            admission[item["request_id"]].append(item)
    starts, finishes = set(), set()
    missing = Counter()
    with gzip.open(path / "model.raw.jsonl.gz", "rt", encoding="utf-8") as stream:
        for event in map(json.loads, stream):
            key = (event["event"], event["id"])
            if key not in remaining:
                raise ValueError("Unexpected or duplicate event in raw trace")
            remaining.remove(key)
            counterpart = audit[key]
            if {k: v for k, v in event.items() if k not in {"raw", "request"}} != {
                    k: v for k, v in counterpart.items() if k not in {"raw", "request"}}:
                raise ValueError("Raw and compact event metadata disagree")
            if event["event"] == "start":
                starts.add(event["id"])
                if offline_swe_tools and any(t.get("function", {}).get("name") == "websearch"
                                             for t in event["request"].get("tools", [])):
                    raise ValueError("Offline SWE configuration still advertised interactive web search")
                attempts = admission.get(event["id"], [])
                if attempts:
                    packed = json.dumps(event["request"], sort_keys=True, ensure_ascii=False).encode()
                    digest = hashlib.sha256(packed).hexdigest()
                    for sequence, item in enumerate(attempts, start=1):
                        denial = json.loads(item["raw"])
                        if (item["body_sha256"] != digest or item["retry_number"] != sequence or model != "GigaChat/GigaChat-4-708B-A41"
                                or item["status"] != 429 or set(denial) != {"status", "message"} or denial["status"] != 429
                                or str(denial["message"]).strip().casefold() != "too many requests" or item["delay_s"] < 30):
                            raise ValueError("Provider admission event did not preserve the original request")
            elif event["event"] == "finish":
                finishes.add(event["id"])
                if len(admission.get(event["id"], ())) != event.get("cloud_admission_retries", 0):
                    raise ValueError("Upstream throttle receipts disagree with gateway metadata")
                raw = event.get("raw")
                if not isinstance(raw, str):
                    raise ValueError("Raw provider response is absent")
                summary = summarize(raw.encode(), any(line.startswith("data:") for line in raw.splitlines()))
                if any(counterpart.get(k) != v for k, v in summary.items()):
                    raise ValueError("Response summary does not match the saved provider response")
                usage = event.get("usage")
                if not isinstance(usage, dict):
                    missing["usage_object"] += 1
                    continue
                for field in ("prompt_tokens", "completion_tokens"):
                    if report.number(usage.get(field)) is None:
                        missing[field] += 1
                if report.number((usage.get("prompt_tokens_details") or {}).get("cached_tokens")) is None:
                    missing["cached_tokens"] += 1
                if report.number((usage.get("completion_tokens_details") or {}).get("reasoning_tokens")) is None:
                    missing["reasoning_tokens"] += 1
                if model == "deepseek-v4.1-flash":
                    if report.number(usage.get("cost")) is None:
                        missing["go_cost"] += 1
                    billing = usage.get("opencode") or {}
                    if not isinstance(billing.get("billing_source"), str):
                        missing["go_billing_source"] += 1
                    counts = billing.get("tokens") or {}
                    if any(report.number(counts.get(k)) is None for k in ("input", "cache_read", "cache_write_5m", "cache_write_1h")):
                        missing["go_billing_token_breakdown"] += 1
    if set(admission) - starts:
        raise ValueError("Upstream admission receipt does not have a recorded request")
    if remaining:
        raise ValueError("Compact events absent from raw trace")
    return {"compact_trace_sha256": sha(path / "model.jsonl"),
            **({"admission_receipts_sha256": sha(admission_file)} if admission_file.exists() else {}),
            "requests_without_finish": len(starts - finishes),
            "finishes_without_request": len(finishes - starts), "provider_fields_missing": dict(missing)}


def rubric_counts(receipt, expected):
    labels = receipt.get("criteria", {})
    if set(labels) != set(expected):
        raise ValueError("Review criteria differ from the frozen rubric")
    counts = Counter(value.get("status") for value in labels.values())
    if set(counts) - {"pass", "fail", "unverified"}:
        raise ValueError("Unexpected rubric verdict")
    verdict = "failed" if counts["fail"] else "pending" if counts["unverified"] else "passed"
    return counts, verdict


def frontend_review_evidence(path, receipt, evidence):
    """Check the independent browser record against the archived build and its snapshots."""
    if receipt.get("source") != "archived_build_browser" or receipt.get("browser_returncode") != 0:
        return "Independent frontend browser review incomplete"
    if receipt.get("session_sha256") != evidence.get("session_sha256"):
        raise ValueError("Frontend functional review does not match its archive")
    directory_name = receipt.get("review_directory")
    if (not isinstance(directory_name, str) or Path(directory_name).name != directory_name
            or not directory_name.startswith("frontend-review-")):
        raise ValueError("Invalid independent browser review directory")
    directory = path / directory_name
    required = ("source.json", "workflow-results.json", "api-audit.jsonl", "desktop.png", "mobile.png")
    if any(not (directory / name).is_file() or not (directory / name).stat().st_size for name in required):
        return "Independent frontend browser evidence incomplete"
    source = read(directory / "source.json")
    expected = evidence.get("workspace_sources_sha256", {})
    exported = source.get("dist_sha256") or {}
    if (source.get("session_sha256") != evidence["session_sha256"] or not exported
            or any(expected.get(name) != digest for name, digest in exported.items())):
        raise ValueError("Independent browser build hashes disagree with archived files")
    if any(sha(directory / name) != digest for name, digest in exported.items()):
        raise ValueError("Copied frontend build differs from its verification manifest")
    if sha(directory / "trusted_api.py") != source.get("trusted_api_sha256"):
        raise ValueError("Trusted API differs from the independent browser manifest")
    artifacts = {name: sha(directory / name) for name in required}
    for name, label in receipt["criteria"].items():
        reference = label.get("evidence")
        if not reference:
            if label["status"] in ("pass", "fail"):
                return f"Snapshot evidence missing for frontend check {name}"
            continue
        relative = PurePosixPath(reference)
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise ValueError("Invalid frontend snapshot reference")
        target = path / relative if relative.parts[0] == "browser" else directory / relative
        if not target.is_file() or sha(target) != label.get("sha256"):
            raise ValueError(f"Snapshot hash disagrees with frontend criterion {name}")
        artifacts[f"criterion:{name}"] = label["sha256"]
    manual = receipt.get("manual_diagnosis")
    if manual:
        if Path(manual).name != manual:
            raise ValueError("Invalid manual functional diagnosis reference")
        diagnosis = read(directory / manual)
        if (diagnosis.get("session_sha256") != evidence["session_sha256"]
                or diagnosis.get("workflow_receipt_sha256") != artifacts["workflow-results.json"]):
            raise ValueError("Manual functional diagnosis lost its original evidence")
        for member, details in diagnosis.get("archive_source_evidence", {}).items():
            if expected.get(str(PurePosixPath(member))) != details.get("sha256"):
                raise ValueError("Manual functional diagnosis source differs from the archive")
        artifacts[manual] = sha(directory / manual)
    evidence["frontend_review_artifacts_sha256"] = artifacts
    return None


def remaining_evaluation(row, path, evidence):
    """Separate a completed model's failed deliverable from an absent verifier receipt."""
    family = row["family"]
    sources = evidence.get("workspace_sources_sha256", {})
    if family == "bi":
        if not (path / "bi-assessment.json").is_file():
            return "BI assessment missing"
        assessment = read(path / "bi-assessment.json")
        if assessment.get("case_id") != row["case_id"]:
            raise ValueError("BI assessment does not match the case")
        from bi_memo_review import PACK
        from bi.casepack import assess
        if assess(PACK, row["case_id"], path) != assessment:
            raise ValueError("Recomputed BI assessment does not match its saved receipt")
        if row.get("table_status") == "match" and "sverka.csv" not in sources:
            raise ValueError("Matching BI table is absent from the archived workspace")
        memo = assessment.get("memo") or {}
        if memo.get("source") == "brief.md" and "brief.md" not in sources:
            raise ValueError("BI memo source is absent from the archive")
        if memo.get("source") and memo.get("text"):
            from bi_memo_review import CRITERIA
            review_path = path / "bi-memo-review.json"
            if not review_path.is_file():
                return "BI memo rubric pending"
            receipt = read(review_path)
            rubric = PACK / "private/review.md"
            answer = PACK / "private/answers" / (row["case_id"] + ".json")
            if (receipt.get("bi_assessment_sha256") != sha(path / "bi-assessment.json")
                    or receipt.get("case_id") != row["case_id"]
                    or set(receipt.get("criteria", {})) != set(CRITERIA)
                    or receipt.get("rubric_sha256") != sha(rubric) or receipt.get("answer_sha256") != sha(answer)):
                raise ValueError("BI memo review does not match the original assessment and frozen rubric")
            _, verdict = rubric_counts(receipt, CRITERIA)
            if receipt.get("memo_review") != verdict:
                raise ValueError("BI memo criterion verdicts disagree with the total")
            if row.get("memo_review") not in ("passed", "failed"):
                return "BI memo rubric pending"
        elif row.get("memo_review") not in ("missing", "failed"):
            return "BI memo availability unverified"
    elif family == "ticket_history":
        if not (path / "history-results.json").is_file():
            return "Backend test receipt missing"
        if "history-results.json" in sources:
            # The archive contains a JSON representation of the same test verdict;
            # the independently saved host receipt may differ in whitespace.
            with tarfile.open(path / "session.tar.gz") as archive:
                archived = next(m for m in archive.getmembers() if PurePosixPath(m.name) == PurePosixPath("history-results.json"))
                with archive.extractfile(archived) as content:
                    host_receipt = read(path / "history-results.json")
                    # The host verifier adds subprocess returncode to the copied JSON.
                    host_receipt.pop("returncode", None)
                    if json.load(content) != host_receipt:
                        raise ValueError("Backend archived and host verification results disagree")
        if row.get("history_passed") and row.get("regression_passed") and not any(Path(name).suffix == ".py" for name in sources):
            return "Backend source files missing from archive"
    elif family == "frontend" and row.get("build") != "failed":
        if row.get("build") != "passed" or not (path / "browser.json").is_file():
            return "Frontend build or browser capture missing"
        if not any(Path(name).suffix in (".ts", ".tsx", ".js", ".jsx", ".vue", ".svelte", ".html", ".css")
                   and not Path(name).parts[0] == "dist" for name in sources):
            return "Frontend source files missing from archive"
        browser = read(path / "browser.json")
        views = set(browser.get("screenshots") or [])
        if not {"desktop.png", "mobile.png"}.issubset(views) or not browser.get("video"):
            return "Frontend screenshots or video not recorded"
        visual = {}
        for name in sorted(views | {browser["video"]}):
            if Path(name).name != name:
                raise ValueError("Unexpected browser artifact path")
            source = path / "browser" / name
            if not source.is_file() or not source.stat().st_size:
                return "Frontend screenshot or video file missing"
            visual[name] = sha(source)
        evidence["browser_artifacts_sha256"] = visual
        review_path = path / "frontend-review.json"
        if not review_path.is_file():
            return "Frontend functional review pending"
        receipt = read(review_path)
        from review_frontend import CRITERIA
        if set(receipt.get("criteria", {})) != set(CRITERIA):
            raise ValueError("Frontend functional review does not match its rubric")
        counts, verdict = rubric_counts(receipt, CRITERIA)
        if (receipt.get("functional_review") != verdict or receipt.get("passed") != counts["pass"]
                or receipt.get("failed") != counts["fail"] or receipt.get("unverified") != counts["unverified"]):
            raise ValueError("Frontend criterion verdicts disagree with their totals")
        reason = frontend_review_evidence(path, receipt, evidence)
        if reason:
            return reason
        # A confirmed functional failure decides the overall verdict, even if
        # other checks depend on the broken feature and cannot be exercised.
        if row.get("functional_review") not in ("passed", "failed"):
            return "Frontend functional review pending"
    elif family == "swe":
        if not (path / "evaluation.json").is_file():
            return "SWE official evaluation missing"
        evaluation = read(path / "evaluation.json")
        if evaluation.get("status") not in ("evaluated", "invalid_patch"):
            return "SWE official evaluation not completed"
        if not (path / "model.patch").is_file() or not (path / "patch.json").is_file():
            return "SWE patch export missing"
        patch = path / "model.patch"
        receipt = read(path / "patch.json")
        digest = sha(patch)
        if (receipt.get("sha256") != digest or receipt.get("bytes") != patch.stat().st_size
                or evidence.get("workspace_sources_sha256", {}).get("model.patch") != digest
                or evaluation.get("prediction_sha256") != digest or evaluation.get("base_commit") != receipt.get("base_commit")
                or evaluation.get("instance_id") != row["case_id"] or evaluation.get("variant") != "prediction"):
            raise ValueError("SWE patch, archive and official evaluation disagree")
        if evaluation["status"] == "evaluated":
            official = path / "official-evaluation"
            if not (official / "report.json").is_file() or not (official / "reward.txt").is_file():
                return "SWE original verifier report or reward missing"
            reward = (official / "reward.txt").read_text().strip()
            if reward not in ("0", "1") or evaluation.get("reward") != int(reward) or (reward == "1") != evaluation.get("resolved"):
                raise ValueError("SWE reward and evaluation disagree")
            if read(official / "report.json").get("resolved") != evaluation.get("resolved"):
                raise ValueError("SWE original verifier report and evaluation disagree")
            evidence["official_verifier_sha256"] = {name: sha(official / name) for name in ("report.json", "reward.txt")}
    return None


def verify_final(run):
    # The scorer and orchestrator operate read-only when used through these functions.
    from parallel_series import rerun_reason
    from run_series import plan as canonical_plan
    from frontend.run import USAGE_FIELDS
    from score import score, final_message
    from attempt import native_id

    base = verify(run)
    entries = rows(run / "episodes.jsonl")
    plan = report.plan_rows(run, None)
    planned = {report.key(row) for row in plan}
    profiles = read(run / "provider-profiles.json")
    modes = profiles["common_reasoning_modes"]
    parameters = {(profile["model"], profile["reasoning"]): profile["parameters"]
                  for profile in profiles["verified_profiles"]}
    eligible = {key for key in planned if report.eligibility(key, True, [], modes) == "eligible"}
    problems, warnings = [], []
    invalid_attempts = set()
    family_counts = Counter(key[1] for key in eligible)
    if len(planned) != len(plan) or planned != {report.key(row) for row in canonical_plan()} or family_counts != EXPECTED:
        problems.append("Frozen plan coverage differs from 36 BI / 12 backend / 12 frontend / 4 SWE")
    groups = defaultdict(list)
    known = {}
    hashes = {item["attempt"]: item for item in base["attempts"]}
    for row in entries:
        identity = report.key(row)
        if not row.get("attempt"):
            if identity not in planned or identity in eligible or row.get("status") != "excluded":
                problems.append(f"Unexpected ledger row without attempt: {identity}")
            continue
        if identity not in eligible:
            problems.append(f"Executed condition outside verified scope: {identity}")
            continue
        path = Path(row["attempt"]).resolve()
        item = hashes[path.name]
        try:
            settings, result = read(path / "settings.json"), read(path / "result.json")
            execution = read(path / "execution.json")
            item.update(result_sha256=sha(path / "result.json"), settings_sha256=sha(path / "settings.json"),
                        input_manifest_sha256=sha(path / "input-manifest.json"), execution_sha256=sha(path / "execution.json"),
                        final_message_sha256=sha(path / "final-message.txt"))
            item["evaluation_receipts_sha256"] = {
                name: sha(path / name) for name in ("bi-assessment.json", "bi-memo-review.json", "history-results.json",
                                                     "browser.json", "frontend-review.json", "patch.json", "evaluation.json")
                if (path / name).is_file()}
            if report.key(result) != identity or result.get("attempt") != row["attempt"]:
                raise ValueError("Result identity disagrees with ledger")
            if settings.get("provider_parameters") != parameters.get((row["model"], row["reasoning"])):
                raise ValueError("Episode provider parameters disagree with the verified profile")
            for field in ("status", "visible_final", "session_verified", "agent_started", "native_id", "restored_conversation", *USAGE_FIELDS):
                if field not in row or field not in result or result[field] != row[field]:
                    raise ValueError(f"Result and ledger disagree on {field}")
            for field in ("status", "duration_s", "returncode", "session_export", "error", "sandbox_retained"):
                if execution.get(field) != result.get(field):
                    raise ValueError(f"Execution and result disagree on {field}")
            measured = score(path, write=False)
            expected_usage = result
            adjustment = path / "usage-reconciliation.json"
            if adjustment.is_file():
                from reconcile_usage import verify as verify_usage
                adjusted = verify_usage(path)
                expected_usage = adjusted["final_usage"]
                item["reconciliation_sha256"] = sha(adjustment)
                item["late_relay_events"] = len(adjusted["late_events"])
            for field in USAGE_FIELDS:
                if measured[field] != expected_usage[field]:
                    raise ValueError(f"Recomputed usage disagrees on {field}")
            saved_text = (path / "final-message.txt").read_text()
            if saved_text != final_message(path, row["agent"]) or bool(saved_text.strip()) != row["visible_final"]:
                raise ValueError("Final-message file or flag does not match the native CLI output")
            if native_id(path, row["agent"]) != row["native_id"]:
                raise ValueError("Native session ID does not match its CLI log")
            if row["session_verified"]:
                archive = read(path / "session.json")
                item["workspace_sources_sha256"] = archive_details(path, archive)
                item["native_session_files"] = [name for name in archive["files"] if name.startswith("./state/")
                                                and ("/sessions/" in name and not name.endswith(".lock") or name.endswith("/opencode.db"))]
            if "model_trace_sha256" in item:
                item.update(trace_details(path, row["model"], offline_swe_tools=settings.get("swe_websearch") is False))
            elif row["model_requests"]:
                raise ValueError("Model requests have no raw trace")
            previous = settings.get("replaces_technical_attempt")
            parent = settings.get("parent")
            if previous or row.get("kind") == "technical_rerun":
                old = known.get(previous)
                if (not old or parent or row.get("kind") != "technical_rerun" or row.get("replaces_technical_attempt") != previous
                        or result.get("replaces_technical_attempt") != previous or not rerun_reason(old)
                        or report.key(old) != identity or settings.get("native_id")
                        or previous != groups[identity][-1].get("attempt")
                        or settings.get("rerun_reason") != rerun_reason(old)
                        or (row.get("native_id") and row["native_id"] == old.get("native_id"))
                        or sha(Path(previous) / "input-manifest.json") != item["input_manifest_sha256"]):
                    raise ValueError("Clean technical rerun does not point to an earlier technical episode with identical inputs")
                item["replaces_technical_attempt"] = Path(previous).name
            elif parent or row.get("kind") == "resume":
                old = known.get(parent)
                if (not old or row.get("kind") != "resume" or report.key(old) != identity
                        or settings.get("native_id") != old.get("native_id")
                        or sha(Path(parent) / "input-manifest.json") != item["input_manifest_sha256"]
                        or (row.get("visible_final") and not row.get("restored_conversation"))):
                    raise ValueError("Resume linkage or native conversation does not match its parent")
                item["resumes_attempt"] = Path(parent).name
            elif groups[identity] and not rerun_reason(groups[identity][-1]):
                raise ValueError("Unexpected duplicate execution of a nontechnical result")
        except (OSError, ValueError, KeyError, TypeError, tarfile.TarError) as exc:
            problems.append(f"{path.name}: {exc}")
            invalid_attempts.add(path.name)
        known[row["attempt"]] = row
        groups[identity].append(report.enrich(row, run, warnings))

    completed, pending, finished_cells = Counter(), [], []
    outcomes = Counter()
    for identity in sorted(eligible):
        episodes = groups[identity]
        cell = dict(zip(report.IDENTITY, identity))
        if not episodes:
            pending.append({**cell, "reason": "not_run", "stage": "not_run"})
            continue
        last = episodes[-1]
        attempt = Path(last["attempt"])
        evidence = hashes[attempt.name]
        if attempt.name in invalid_attempts:
            pending.append({**cell, "attempt": attempt.name, "reason": "invalid episode evidence", "stage": "integrity"})
            continue
        aggregate = report.combine(identity, True, episodes, modes)
        reason = rerun_reason(last)
        if reason or not report.terminal(last) or not last.get("session_verified"):
            stage = "evaluation" if reason == "evaluation infrastructure error" and report.terminal(last) else "technical"
            pending.append({**cell, "attempt": attempt.name, "reason": reason or "terminal result or verified session unavailable", "stage": stage})
            continue
        if not last.get("native_id") or not evidence.get("native_session_files"):
            pending.append({**cell, "attempt": attempt.name, "reason": "native conversation export unavailable", "stage": "technical"})
            continue
        if evidence.get("requests_without_finish") or evidence.get("finishes_without_request"):
            pending.append({**cell, "attempt": attempt.name, "reason": "incomplete provider trace", "stage": "technical"})
            continue
        try:
            reason = remaining_evaluation(last, attempt, evidence)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            problems.append(f"{attempt.name}: {exc}")
            reason = "invalid evaluation evidence"
        verdict = aggregate["evaluation"]
        if reason or verdict not in ("passed", "failed"):
            pending.append({**cell, "attempt": attempt.name, "reason": reason or "evaluation pending", "evaluation": verdict, "stage": "evaluation"})
            continue
        completed[identity[1]] += 1
        # hosted_report.evaluation grades the BI table; the memo is another
        # required deliverable and has its own recorded verdict.
        model_outcome = verdict
        if identity[1] == "bi" and last.get("memo_review") in ("failed", "missing"):
            model_outcome = "failed"
        outcomes[f"{identity[1]}:{model_outcome}"] += 1
        finished_cells.append({**cell, "attempt": attempt.name, "evaluation": verdict,
                               "model_outcome": model_outcome,
                               **{key: last[key] for key in ("table_status", "memo_review", "history_passed", "regression_passed",
                                                            "build", "functional_review", "swe_resolved") if key in last},
                               "prior_technical_attempts": [Path(r["attempt"]).name for r in json.loads(
                                   aggregate.get("previous_technical_episodes") or "[]")],
                               "prestart_attempts": [Path(r["attempt"]).name for r in json.loads(
                                   aggregate.get("prestart_episodes") or "[]")],
                               "comparison_episodes": [Path(p).name for p in json.loads(
                                   aggregate.get("comparison_episodes") or "[]")]})

    provider_omissions = defaultdict(Counter)
    for target, row in known.items():
        provider_omissions[row["model"]].update(hashes[Path(target).name].get("provider_fields_missing", {}))
    return {**base, "final_complete": not pending and not problems and not warnings,
            "plan_sha256": sha(run / "plan.json"), "provider_profiles_sha256": sha(run / "provider-profiles.json"),
            "conditions_planned": len(planned), "conditions_eligible": len(eligible), "eligible_by_family": dict(family_counts),
            "excluded_conditions_by_reason": dict(Counter(report.eligibility(key, True, [], modes) for key in planned - eligible)),
            "completed_by_family": {family: completed[family] for family in EXPECTED},
            "model_outcomes": dict(outcomes), "completed_conditions": finished_cells,
            "provider_field_omissions_by_model": {model: dict(counts) for model, counts in provider_omissions.items()},
            "remaining_conditions": pending,
            "integrity_problems": problems, "evaluation_warnings": warnings}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--final", action="store_true", help="Check every eligible condition and its final evaluation")
    args = parser.parse_args()
    if args.final:
        final = verify_final(args.run)
        print(json.dumps(final, indent=2))
        sys.exit(0 if final["final_complete"] else 1)
    print(json.dumps(verify(args.run), indent=2))
