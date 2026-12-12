"""Summarize the recorded hosted-model comparison without rerunning an agent."""

import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
import gzip
import hashlib
import json
import math
from pathlib import Path
import statistics
import tempfile
from urllib.parse import quote


ROOT = Path(__file__).resolve().parent
IDENTITY = ("model", "family", "case_id", "agent", "reasoning", "repeat")
METRICS = ("duration_s", "elapsed_with_setup_s", "model_requests",
           "requests_with_usage", "input_tokens_recorded", "cached_input_tokens_recorded",
           "output_tokens_recorded", "http_error_responses", "length_finishes",
           "input_tokens_total", "cache_details_omitted", "go_billed_input_receipts",
           "reasoning_tokens_recorded", "reasoning_usage_receipts",
           "go_prompt_difference_receipts", "go_cost_usd_recorded", "go_list_cost_usd_recorded",
           "go_allowance_usd_recorded", "go_billing_receipts", "gateway_queue_seconds", "gateway_queue_receipts",
           "cloud_admission_retries")
MODEL_NAMES = {
    "GigaChat/GigaChat-4-708B-A41": "GigaChat 708B",
    "deepseek-v4.1-flash": "DeepSeek V4.1 Flash 1017",
}
FAMILIES = {"bi": "BI", "ticket_history": "История заявок", "frontend": "Фронтенд",
            "swe": "SWE-rebench"}
# The frozen selection included this issue, but the executable maintenance scope
# excludes it for both models. Preserve its original plan entries for auditing.
SCOPE_EXCLUDED_SWES = frozenset({"HKUDS__nanobot-4274"})
TIMING_NAMES = {"sequential": "последовательно", "paired": "одновременно", "solo_parallel_batch": "одиночный в параллельной серии",
                "pending_peer": "парный замер ожидает второй записи", "mixed": "смешанный", "unknown": "не установлен"}
COLUMNS = (
    *IDENTITY, "planned", "eligibility", "eligible", "status", "episode_count", "agent_started", "visible_final",
    "comparison_episode_count", "comparison_agent_started", "comparison_status", "technical_reruns",
    "previous_technical_episode_count", "prestart_episode_count",
    "parallelism_observed", "timing_mode", "parallelism_per_episode", "agent_overlap_s",
    "session_verified", "continuations", "restored_conversation", *METRICS, "usage_complete",
    "input_counters_available", "go_billing_sources", "technical_interruption", "technical_interruption_any",
    "evaluation", "assessment_attempt", "table_status", "memo_review", "history_passed",
    "regression_passed", "build", "browser_capture", "functional_review", "swe_resolved",
    "memo_checks_passed", "memo_checks_failed", "memo_checks_unverified",
    "frontend_checks_passed", "frontend_checks_failed", "frontend_checks_unverified", "frontend_review_directory",
    "last_attempt", "episodes", "comparison_episodes", "previous_technical_episodes", "prestart_episodes",
    *(f"previous_{name}" for name in METRICS), *(f"all_{name}" for name in METRICS),
    *(f"prestart_{name}" for name in METRICS), "previous_go_billing_sources", "all_go_billing_sources",
)


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def plan_rows(run, plan):
    if plan is None:
        path = run / "plan.json"
        if not path.is_file():
            return []
        plan = load_json(path)
    if isinstance(plan, list):
        return plan
    if isinstance(plan, dict):
        for name in ("ordered", "attempts", "rows", "cells", "plan"):
            if isinstance(plan.get(name), list):
                return plan[name]
    raise ValueError("Expected a planned list of individual comparison cells")


def key(row):
    values = tuple(row.get(field) for field in IDENTITY)
    if any(v is None for v in values):
        raise ValueError("Record lacks its planned comparison identity")
    if type(row["reasoning"]) is not bool:
        raise ValueError("Reasoning must be the frozen boolean setting")
    return values


def episodes(path, warnings):
    if not path.is_file():
        return []
    rows = []
    seen = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
            if not isinstance(entry, dict):
                raise ValueError("Ledger row is not an object")
            result = entry.get("result") or {}
            if not isinstance(result, dict):
                raise ValueError("Ledger result is not an object")
            row = {**entry, **result}
            # The outer comparison identity, when present, is the scheduled cell.
            for field in (*IDENTITY, "kind", "attempt", "replaces_technical_attempt"):
                if field in entry:
                    if field in IDENTITY and field in result and result[field] != entry[field]:
                        raise ValueError("Result identity differs from ledger identity")
                    row[field] = entry[field]
            if (row.get("mode") in ("smoke", "calibration") or row.get("phase") == "calibration"
                    or row.get("case_id") == "setup-01"):
                continue
            key(row)
            attempt = row.get("attempt")
            if attempt and attempt in seen:
                if seen[attempt] != row:
                    raise ValueError("Conflicting records for one attempt")
                continue
            if attempt:
                seen[attempt] = row
            rows.append(row)
        except (ValueError, TypeError, KeyError):
            # A writer may be between writes when a snapshot is requested.
            warnings.append(f"Строка {number} журнала не прочитана полностью.")
    return rows


def attempt_path(run, value):
    if not isinstance(value, str) or not value:
        return None
    path = Path(value)
    if path.is_absolute():
        return path
    for candidate in (ROOT / path, run / path, ROOT / ".work" / path):
        if candidate.is_dir():
            return candidate
    return ROOT / path


def optional_json(path, warnings):
    if not path.is_file():
        return {}
    try:
        data = load_json(path)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError, UnicodeError):
        pass
    warnings.append(f"Не удалось прочитать {path.name} в {path.parent.name}.")
    return {}


def trace_receipts(attempt, warnings):
    """Use the original provider usage objects from the compact or compressed trace."""
    trace, compressed = attempt / "model.jsonl", attempt / "model.raw.jsonl.gz"
    if trace.is_file():
        stream = trace.open("rt", encoding="utf-8")
    elif compressed.is_file():
        stream = gzip.open(compressed, "rt", encoding="utf-8")
    else:
        return []
    records = {}
    incomplete = False
    with stream:
        try:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    incomplete = True
                    continue
                if row.get("event") == "finish" and row.get("id") is not None:
                    records[row["id"]] = row
        except (EOFError, OSError, UnicodeError):
            incomplete = True
    if incomplete:
        warnings.append(f"Часть счётчиков API не прочитана в {attempt.name}.")
    return list(records.values())


def provider_metrics(row, attempt, warnings):
    receipts = trace_receipts(attempt, warnings)
    if not receipts:
        return {}
    usage = [r["usage"] for r in receipts if isinstance(r.get("usage"), dict)]
    total_inputs = []
    omitted, differences, go_input_receipts = 0, 0, 0
    go_cost, list_cost, allowance, reasoning = [], [], [], []
    billing = Counter()
    known_basis = row["model"] in MODEL_NAMES
    cloud = row["model"] == "GigaChat/GigaChat-4-708B-A41"
    for item in usage:
        prompt = number(item.get("prompt_tokens"))
        cache = number((item.get("prompt_tokens_details") or {}).get("cached_tokens"))
        reasoning.append(number((item.get("completion_tokens_details") or {}).get("reasoning_tokens")))
        omitted += cache is None
        if cloud:
            # Cloud's returned cached_tokens regularly exceeds prompt_tokens.
            # Interpret prompt_tokens as the fresh-input counter for this route.
            total_inputs.append(None if prompt is None else prompt + (cache or 0))
        elif row["model"] == "deepseek-v4.1-flash":
            opencode = item.get("opencode") or {}
            tokens = opencode.get("tokens") or {}
            categories = [number(tokens.get(k)) for k in ("input", "cache_read", "cache_write_5m", "cache_write_1h")]
            if all(v is not None for v in categories):
                amount = sum(categories)
                differences += prompt is not None and amount != prompt
                total_inputs.append(amount)
                go_input_receipts += 1
            else:
                # The observed Chat Completions prompt counter includes cache for Go.
                total_inputs.append(prompt)
            source = opencode.get("billing_source")
            if isinstance(source, str):
                billing[source] += 1
            go_cost.append(number(item.get("cost")))
            list_cost.append(number(opencode.get("list_cost")))
            allowance.append(number(opencode.get("allowance")))
    if not known_basis:
        return {}
    values = {
        "input_tokens_total": sum_known(total_inputs),
        "cache_details_omitted": omitted,
        "gateway_queue_seconds": sum_known(number(r.get("local_queue_s")) for r in receipts),
        "gateway_queue_receipts": sum(number(r.get("local_queue_s")) is not None for r in receipts),
        "cloud_admission_retries": sum(r.get("cloud_admission_retries", 0) for r in receipts),
        "reasoning_tokens_recorded": sum_known(reasoning),
        "reasoning_usage_receipts": sum(v is not None for v in reasoning),
        "input_counters_available": (row.get("usage_complete") is True and len(usage) == len(total_inputs)
                                     and bool(total_inputs) and all(v is not None for v in total_inputs)),
    }
    if not cloud:
        values.update(go_billed_input_receipts=go_input_receipts, go_prompt_difference_receipts=differences,
                      go_cost_usd_recorded=sum_known(go_cost), go_list_cost_usd_recorded=sum_known(list_cost),
                      go_allowance_usd_recorded=sum_known(allowance),
                      go_billing_receipts=sum(v is not None for v in go_cost), go_billing_sources=dict(billing))
    return values


def enrich(row, run, warnings):
    path = attempt_path(run, row.get("attempt"))
    if path is None:
        return dict(row)
    # Local verifier receipts may be saved after the episode reaches the ledger.
    # Read only fields produced by the measuring code.
    output = dict(row)
    adjustment = optional_json(path / "usage-reconciliation.json", warnings)
    if adjustment:
        output.update(adjustment["final_usage"])
    execution = optional_json(path / "execution.json", warnings)
    settings = optional_json(path / "settings.json", warnings)
    start = optional_json(path / "agent-start.json", warnings)
    output["agent_started_at"] = number(start.get("time"))
    requested = settings.get("parallelism", row.get("parallelism", 1))
    output["parallelism_requested"] = requested if type(requested) is int and requested > 0 else None
    output.update(provider_metrics(output, path, warnings))
    for name in ("elapsed_with_setup_s", "session_export"):
        if output.get(name) is None and name in execution:
            output[name] = execution[name]
    if row["family"] == "bi":
        assessment = path / "bi-assessment.json"
        receipt = optional_json(assessment, warnings)
        if isinstance(receipt.get("table"), dict):
            output["table_status"] = receipt["table"].get("status")
        if isinstance(receipt.get("memo"), dict):
            output["memo_review"] = receipt["memo"].get("review")
        reviewed = optional_json(path / "bi-memo-review.json", warnings)
        if reviewed:
            digest = hashlib.sha256(assessment.read_bytes()).hexdigest() if assessment.is_file() else None
            if digest and reviewed.get("bi_assessment_sha256") == digest and reviewed.get("case_id") == row["case_id"]:
                output["memo_review"] = reviewed.get("memo_review")
                labels = Counter(v.get("status") for v in reviewed.get("criteria", {}).values())
                for status, name in (("pass", "passed"), ("fail", "failed"), ("unverified", "unverified")):
                    output[f"memo_checks_{name}"] = labels[status]
            else:
                warnings.append(f"Рецензия записки не совпадает с исходной квитанцией в {path.name}.")
    if row["family"] == "ticket_history":
        receipt = optional_json(path / "history-results.json", warnings)
        for name in ("history_passed", "regression_passed"):
            if name in receipt:
                output[name] = receipt[name]
    if row["family"] == "frontend":
        receipt = optional_json(path / "browser.json", warnings)
        if "functional_review" in receipt:
            output["functional_review"] = receipt["functional_review"]
        reviewed = optional_json(path / "frontend-review.json", warnings)
        recorded = optional_json(path / "session.json", warnings) if reviewed.get("session_sha256") else {}
        verified = not reviewed.get("session_sha256") or reviewed["session_sha256"] == recorded.get("sha256")
        if verified and reviewed.get("functional_review") in ("passed", "failed", "pending"):
            output["functional_review"] = reviewed["functional_review"]
            for name in ("passed", "failed", "unverified"):
                output[f"frontend_checks_{name}"] = reviewed.get(name)
            directory = reviewed.get("review_directory")
            if isinstance(directory, str) and Path(directory).name == directory and directory.startswith("frontend-review-"):
                output["frontend_review_directory"] = directory
    if row["family"] == "swe":
        for filename in (path / "evaluation.json", path / "evaluation" / "evaluation.json"):
            receipt = optional_json(filename, warnings)
            if receipt.get("status") in ("evaluated", "invalid_patch"):
                output["swe_resolved"] = receipt.get("resolved")
                break
    return output


def number(value):
    return value if type(value) in (float, int) and math.isfinite(value) else None


def sum_known(values):
    known = [v for value in values if (v := number(value)) is not None]
    return sum(known) if known else None


def terminal(row):
    return (row.get("status") == "finished" and row.get("visible_final") is True
            and (not row.get("parent") or row.get("restored_conversation") is True))


def mark_parallelism(rows):
    """Measure overlaps among recorded agent execution intervals.

    Requested lane width is metadata, not evidence of simultaneous execution.
    A recorded pair may contain one earlier sequential run or a resumed episode.
    """
    intervals = []
    counterparts = defaultdict(set)
    for row in rows:
        if row.get("status") == "excluded" or not row.get("attempt"):
            continue
        identity = tuple(row[k] for k in IDENTITY if k != "model")
        counterparts[identity].add(row["model"])
        start, duration = number(row.get("agent_started_at")), number(row.get("duration_s"))
        if start is not None and duration is not None and duration > 0 and row.get("agent_started"):
            intervals.append((row, start, start + duration))
    for row, start, end in intervals:
        changes = []
        for peer, peer_start, peer_end in intervals:
            if peer is row:
                continue
            left, right = max(start, peer_start), min(end, peer_end)
            if left < right:
                changes.extend(((left, 1), (right, -1)))
        concurrent, peak, overlap, previous = 0, 0, 0.0, start
        for instant, change in sorted(changes):
            if concurrent:
                overlap += instant - previous
            concurrent += change
            peak = max(peak, concurrent)
            previous = instant
        row["parallelism_observed"] = 1 + peak
        row["agent_overlap_s"] = round(overlap, 3)
        if peak:
            row["timing_mode"] = "paired"
        elif row.get("parallelism_requested") == 1:
            row["timing_mode"] = "sequential"
        elif row.get("parallelism_requested") is None:
            row["timing_mode"] = "unknown"
        else:
            identity = tuple(row[k] for k in IDENTITY if k != "model")
            row["timing_mode"] = ("solo_parallel_batch" if len(counterparts[identity]) > 1
                                  else "pending_peer")


def eligibility(identity, planned, rows, modes):
    model, family, case, agent, reasoning, repeat = identity
    if any(r.get("status") == "excluded" for r in rows) or (family == "swe" and case in SCOPE_EXCLUDED_SWES):
        return "excluded_scope"
    if not planned:
        return "unplanned"
    if modes is None:
        return "unknown_profile"
    return "eligible" if reasoning in modes else "unconfirmed_mode"


def technical(row):
    status = row.get("status") or ""
    return bool(status.startswith(("environment_", "execution_"))
                or status in {"quota_checkpoint", "global_budget_checkpoint", "timeout", "agent_error",
                              "interrupted_after_start", "transport_error"}
                or row.get("error")
                or row.get("interruption")
                or row.get("sandbox_retained")
                or row.get("http_error_responses", 0)
                or row.get("length_finishes", 0))


def evaluation(row):
    """Return the observed deliverable result, separately from agent completion."""
    family = row["family"]
    if family == "bi":
        status = row.get("table_status")
        if status == "match":
            return "passed"
        if status in ("mismatch", "missing", "unreadable"):
            # A mismatching table may be a useful checkpoint of interrupted work.
            return "failed" if terminal(row) else "unfinished"
    if family == "ticket_history":
        checks = (row.get("history_passed"), row.get("regression_passed"))
        if all(type(value) is bool for value in checks):
            return "passed" if all(checks) else ("failed" if terminal(row) else "unfinished")
    if family == "frontend":
        # A successful npm build or browser capture is not a functionality verdict.
        verdict = row.get("functional_review")
        if verdict == "passed":
            return "passed"
        if verdict == "failed":
            return "failed" if terminal(row) else "unfinished"
        if row.get("build") == "failed" and terminal(row):
            return "failed"
    if family == "swe":
        resolved = row.get("swe_resolved")
        if type(resolved) is bool:
            return "passed" if resolved else ("failed" if terminal(row) else "unfinished")
    return "pending" if terminal(row) else "unavailable"


def clean_restart(row):
    return row.get("kind") == "technical_rerun" or bool(row.get("replaces_technical_attempt"))


def prestart_failure(row):
    return ((row.get("status") or "").startswith(("environment_", "execution_"))
            and row.get("agent_started") is False and row.get("model_requests") == 0)


def zero_prestart_tokens(row):
    # The execution receipt reports no agent launch and zero model requests.
    # Record known zero token usage, while keeping the actual setup time.
    fields = ("model_requests", "requests_with_usage", "input_tokens_recorded", "cached_input_tokens_recorded",
              "output_tokens_recorded", "input_tokens_total", "reasoning_tokens_recorded", "reasoning_usage_receipts",
              "cache_details_omitted", "go_billed_input_receipts", "go_prompt_difference_receipts", "go_billing_receipts",
              "http_error_responses", "length_finishes")
    return {**row, **{name: 0 for name in fields if row.get(name) is None}}


def episode_information(row):
    """Preserve the outcomes and receipt counters of every discarded technical run."""
    return {"attempt": row["attempt"], "kind": row.get("kind"), "status": row.get("status"),
            "agent_started": row.get("agent_started"), "visible_final": terminal(row), "evaluation": evaluation(row),
            "interruption": row.get("interruption"), "session_verified": row.get("session_verified"),
            "replaces_technical_attempt": row.get("replaces_technical_attempt"),
            "retryable": row.get("retryable"), "usage_complete": row.get("usage_complete"),
            **{name: row.get(name) for name in METRICS}}


def billing_sources(rows):
    sources = Counter()
    for row in rows:
        sources.update(row.get("go_billing_sources") or {})
    return json.dumps(dict(sources), sort_keys=True) if sources else None


def summed_metrics(rows):
    values = {name: sum_known(r.get(name) for r in rows) for name in METRICS}
    for name in ("go_cost_usd_recorded", "go_list_cost_usd_recorded", "go_allowance_usd_recorded"):
        if values[name] is not None:
            values[name] = round(values[name], 10)
    values["go_billing_sources"] = billing_sources(rows)
    return values


def combine(identity, planned, rows, modes=None):
    first = dict(zip(IDENTITY, identity))
    disposition = eligibility(identity, planned, rows, modes)
    first.update(eligibility=disposition, eligible=disposition == "eligible" if disposition != "unknown_profile" else None)
    if not rows:
        return {**first, "planned": planned, "status": "not_run", "episode_count": 0,
                "comparison_episode_count": 0, "technical_reruns": 0, "previous_technical_episode_count": 0,
                "prestart_episode_count": 0, "evaluation": "unavailable"}
    last = rows[-1]
    actual = [zero_prestart_tokens(row) if prestart_failure(row) else row
              for row in rows if row.get("attempt") and row.get("status") != "excluded"]
    prestart = [row for row in actual if prestart_failure(row)]
    model_episodes = [row for row in actual if not prestart_failure(row)]
    restarts = [index for index, row in enumerate(model_episodes) if index and clean_restart(row)]
    boundary = restarts[-1] if restarts else 0
    previous, comparison = model_episodes[:boundary], model_episodes[boundary:]
    final_episode = comparison[-1] if comparison else {}
    counted = [row for row in comparison if row.get("model_requests") or row.get("agent_started")]
    value = {**first, "planned": planned, "status": last.get("status", "unknown"),
             "episode_count": len(actual), "agent_started": any(r.get("agent_started") is True
                                                                or terminal(r) for r in actual),
             "comparison_episode_count": len(comparison), "technical_reruns": len(restarts),
             "previous_technical_episode_count": len(previous), "prestart_episode_count": len(prestart),
             "comparison_agent_started": any(r.get("agent_started") is True or terminal(r) for r in comparison),
             "comparison_status": final_episode.get("status"), "visible_final": terminal(final_episode),
             "session_verified": final_episode.get("session_verified", last.get("session_verified")),
             "restored_conversation": final_episode.get("restored_conversation"),
             "continuations": sum(r.get("kind") in ("resume", "continuation", "technical_continuation")
                                  or bool(r.get("parent")) for r in comparison),
             "usage_complete": bool(counted) and all(r.get("usage_complete") is True for r in counted),
             "input_counters_available": bool(counted) and all(r.get("input_counters_available") is True for r in counted),
             "technical_interruption": any(technical(r) for r in comparison),
             "technical_interruption_any": any(technical(r) for r in actual),
             "evaluation": evaluation(final_episode) if final_episode else "unavailable",
             "last_attempt": final_episode.get("attempt"),
             "episodes": json.dumps([r["attempt"] for r in actual], ensure_ascii=False),
             "comparison_episodes": json.dumps([r["attempt"] for r in comparison], ensure_ascii=False),
             "previous_technical_episodes": json.dumps([episode_information(r) for r in previous], ensure_ascii=False),
             "prestart_episodes": json.dumps([episode_information(r) for r in prestart], ensure_ascii=False)}
    timing = [r.get("timing_mode", "unknown") for r in comparison if r.get("agent_started")]
    observed = [r["parallelism_observed"] for r in comparison if r.get("parallelism_observed") is not None]
    if timing:
        value["timing_mode"] = timing[0] if len(set(timing)) == 1 else "mixed"
    if observed:
        value["parallelism_observed"] = max(observed)
        value["agent_overlap_s"] = round(sum(r.get("agent_overlap_s", 0) for r in comparison), 3)
    if actual:
        value["parallelism_per_episode"] = json.dumps([
            {"attempt": Path(r["attempt"]).name, "requested": r.get("parallelism_requested"),
             "observed": r.get("parallelism_observed"), "overlap_s": r.get("agent_overlap_s"),
             "mode": r.get("timing_mode", "unknown"), "comparison": r in comparison,
             "prestart": r in prestart} for r in actual], ensure_ascii=False)
    value.update(summed_metrics(comparison))
    value.update({f"previous_{name}": amount for name, amount in summed_metrics(previous).items()})
    value.update({f"all_{name}": amount for name, amount in summed_metrics(actual).items()})
    value.update({f"prestart_{name}": amount for name, amount in summed_metrics(prestart).items() if name in METRICS})
    for field in ("table_status", "memo_review", "history_passed", "regression_passed",
                  "build", "browser_capture", "functional_review", "swe_resolved",
                  "frontend_checks_passed", "frontend_checks_failed", "frontend_checks_unverified",
                  "frontend_review_directory", "memo_checks_passed", "memo_checks_failed", "memo_checks_unverified"):
        value[field] = final_episode.get(field)
    if value["evaluation"] in ("passed", "failed", "unfinished"):
        value["assessment_attempt"] = final_episode.get("attempt")
    return value


def md(value):
    return str(value).replace("|", "\\|").replace("\n", " ")


def amount(value):
    if value is None:
        return "—"
    return f"{value:,.0f}".replace(",", " ")


def link(path, label, output):
    try:
        target = path.relative_to(output)
    except ValueError:
        target = path.resolve()
    return f"[{label}]({quote(str(target), safe='/:._-')})"


def render(run, rows, warnings):
    shelf = Counter(r["eligibility"] for r in rows if r["planned"])
    runnable = [r for r in rows if r.get("eligible") is True]
    started, completed = sum(bool(r.get("agent_started")) for r in runnable), sum(
        bool(r.get("visible_final")) for r in runnable)
    any_started, any_completed = sum(bool(r.get("agent_started")) for r in rows), sum(
        bool(r.get("visible_final")) for r in rows)
    blocks = Counter((r["eligibility"], r["status"]) for r in rows)
    lines = ["# GigaChat 708B и DeepSeek V4.1 Flash 1017", "",
             f"Исходный план — {sum(r['planned'] for r in rows)} сравнительных попыток. "
             f"Исполнимы по общему профилю API {len(runnable)}, "
             f"ещё {shelf['unconfirmed_mode']} ожидают подтверждения режима, "
             f"{shelf['excluded_scope']} исключены из области теста.", "",
             f"Из {len(runnable)} исполнимых попыток начаты {started}, получено {completed} штатных финальных ответов. "
             f"В журнале {sum(r.get('episode_count', 0) for r in rows)} отдельных эпизодов.", ""]
    reruns = sum(r.get("technical_reruns", 0) for r in rows)
    previous_count = sum(r.get("previous_technical_episode_count", 0) for r in rows)
    prestart_count = sum(r.get("prestart_episode_count", 0) for r in rows)
    if prestart_count:
        lines += [f"Технические события до старта агента — {prestart_count}. "
                  "Для этих записей подтверждены отсутствие запуска и ноль запросов к модели (0 токенов). "
                  "Сами условия остаются доступными для полноценной попытки.", ""]
    if reruns:
        lines += [f"Зафиксированы независимые технические перезапуски — {reruns}. "
                  f"Сохранены исходные эпизоды до перезапуска — {previous_count}. "
                  "В сравнении качества, времени и токенов использован последний независимый запуск "
                  "с его собственными продолжениями. Расходы более ранних эпизодов показаны отдельно.", ""]
    if shelf["unknown_profile"]:
        lines.extend((f"Для {shelf['unknown_profile']} ячеек общего профиля в сохранённых данных пока нет.", ""))
    if any_started != started or any_completed != completed:
        lines.extend((f"По всем записям журнала, включая условия вне подтверждённого профиля, "
                      f"начаты {any_started}, финальные ответы получены в {any_completed}.", ""))
    lines += ["| Исполнимость | Последняя запись | Число попыток |", "| --- | --- | ---: |"]
    lines.extend(f"| {md(disposition)} | {md(state)} | {count} |"
                 for (disposition, state), count in sorted(blocks.items()))
    lines += ["", "## Результаты по моделям и задачам", "",
              "В BI проверяется сверка CSV, в backend — новая функция и регрессия исходного API, "
              "в frontend — функциональный результат после просмотра, в SWE — результат официальной проверки. "
              "Обозначение «пройдено» относится к доступной оценке рабочего результата.", "",
              "| Кейс | Модель | Исходный план / исполнимы | Финальный ответ | Пройдено / оценено | Исполнимые без оценки | "
              "Попытки с техническими событиями | Независимые технические перезапуски | Сбои до старта |",
              "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    groups = defaultdict(list)
    for row in rows:
        groups[(row["family"], row["case_id"], row["model"])].append(row)
    for (family, case, model), group in groups.items():
        passed = sum(r["evaluation"] == "passed" for r in group)
        evaluated = sum(r["evaluation"] in ("passed", "failed") for r in group)
        title = FAMILIES.get(family, family) + (f" / {case}" if case != family else "")
        lines.append(f"| {md(title)} | {md(MODEL_NAMES.get(model, model))} | "
                     f"{sum(r['planned'] for r in group)}/{sum(r.get('eligible') is True for r in group)} | "
                     f"{sum(bool(r.get('visible_final')) for r in group)} | {passed}/{evaluated} | "
                     f"{sum(r.get('eligible') is True and r['evaluation'] in ('pending', 'unavailable', 'unfinished') for r in group)} | "
                     f"{sum(bool(r.get('technical_interruption')) for r in group)} | "
                     f"{sum(r.get('technical_reruns', 0) for r in group)} | "
                     f"{sum(r.get('prestart_episode_count', 0) for r in group)} |")
    lines += ["", "Технические события включают ошибки среды, HTTP, остановки по квоте, "
              "предел длины и сбои оболочки. Они могут сопровождать корректный финальный результат. "
              "Оценка рабочего результата и исход работы агента показаны отдельно. "
              "События до независимого перезапуска сохранены в истории технических эпизодов."]
    lines += ["", "## Записки BI", "",
              "| Кейс | Модель | Сверка CSV совпала | Записки прошли / оценены | Записки ожидают оценки |",
              "| --- | --- | ---: | ---: | ---: |"]
    for (family, case, model), group in groups.items():
        if family != "bi":
            continue
        reviewed = sum(r.get("memo_review") in ("passed", "failed") for r in group)
        pending = sum(r.get("memo_review") == "pending" for r in group)
        lines.append(f"| {md(case)} | {md(MODEL_NAMES.get(model, model))} | "
                     f"{sum(r.get('table_status') == 'match' for r in group)} | "
                     f"{sum(r.get('memo_review') == 'passed' for r in group)}/{reviewed} | {pending} |")
    lines += ["", "## Оболочки и режимы", "",
              "| Модель | Оболочка | Reasoning | Финальный ответ / исполнимо | Пройдено / оценено |",
              "| --- | --- | --- | ---: | ---: |"]
    for model, agent, reasoning in dict.fromkeys((r["model"], r["agent"], r["reasoning"]) for r in rows):
        group = [r for r in rows if (r["model"], r["agent"], r["reasoning"]) == (model, agent, reasoning)]
        passed = sum(r["evaluation"] == "passed" for r in group)
        evaluated = sum(r["evaluation"] in ("passed", "failed") for r in group)
        lines.append(f"| {md(MODEL_NAMES.get(model, model))} | {md(agent)} | {'on' if reasoning else 'off'} | "
                     f"{sum(bool(r.get('visible_final')) for r in group)}/{sum(r.get('eligible') is True for r in group)} | {passed}/{evaluated} |")
    paired = defaultdict(dict)
    for row in rows:
        if row.get("eligible") is True:
            comparison = (row["family"], row["case_id"], row["agent"], row["reasoning"], row["repeat"])
            paired[comparison][row["model"]] = row
    models = set(r["model"] for r in runnable)
    both = sum(set(pair) == models and all(r["evaluation"] in ("passed", "failed") for r in pair.values())
               for pair in paired.values())
    if len(models) == 2:
        lines += ["", f"Обе модели имеют оцениваемый результат в {both} из {len(paired)} исполнимых сопоставимых условий."]
    lines += ["", "## Время и токены", "",
              "Время включает эпизоды текущего самостоятельного запуска каждой попытки, в том числе его продолжения. "
              "Сумма времени агентов при "
              "одновременной работе отличается от длительности эксперимента по часам. "
              "Медианы времени приведены отдельно по условиям замеров. Токены суммируются по полученной статистике API. "
                  "Последняя колонка показывает число попыток с входными счётчиками по всем запросам. "
                  "Наличие таких счётчиков не гарантирует, что провайдер сообщал отдельный размер кеша.", "",
              "Вход с кешем приведён к общей трактовке. У Cloud.ru отдельный счётчик cached_tokens "
              "в наблюдаемых ответах регулярно превышает prompt_tokens. По этому наблюдению "
              "общий вход рассчитан как prompt_tokens + cached_tokens, при отсутствующем "
              "cached_tokens добавляется только объявленный prompt_tokens. Эти значения представляют заявленные "
              "провайдером токены и оценку общей суммы, включая кеш. У Go использованы "
              "раздельные счётчики opencode.tokens.input, cache_read и cache_write; при их отсутствии "
              "берётся наблюдаемый общий prompt_tokens. Исходный входной счётчик сохранён в CSV "
              "как input_tokens_recorded. [Схема счётчиков OpenCode](https://opencode.ai/docs/console/api/inference#cost)", "",
              "| Модель | Сумма времени агентов, с | Запросы | Вход с кешем | Исходный prompt_tokens | "
              "Из кеша | Квитанции без cached_tokens | Выходные токены | Полный учёт |",
              "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for model in dict.fromkeys(row["model"] for row in rows):
        group = [r for r in rows if r["model"] == model]
        values = [sum_known(r.get(k) for r in group) for k in ("duration_s", "model_requests",
                  "input_tokens_total", "input_tokens_recorded", "cached_input_tokens_recorded", "cache_details_omitted",
                  "output_tokens_recorded")]
        started_count = sum(bool(r.get("comparison_agent_started")) for r in group)
        lines.append(f"| {md(MODEL_NAMES.get(model, model))} | {' | '.join(amount(v) for v in values)} | "
                     f"{sum(bool(r.get('input_counters_available')) for r in group)}/{started_count} |")
    timings = defaultdict(list)
    for row in rows:
        if row.get("comparison_agent_started"):
            timings[(row["model"], row.get("timing_mode", "unknown"), row.get("parallelism_observed"))].append(row)
    if timings:
        lines += ["", "### Условия замеров длительности", "",
                  "Перекрытие вычислено по записанным моментам запуска агента и длительности его работы. "
                  "В CSV сохранены заданная и наблюдаемая параллельность для каждого эпизода. "
                  "До получения обеих записей парного запуска наблюдаемая параллельность представляет нижнюю границу. "
                  "В медиану входят попытки со штатным финальным ответом и известной длительностью.", "",
                  "| Модель | Условия | Пик параллельности | Начатые попытки | Финалы | Медиана, с | Сумма времени перекрытия, с |",
                  "| --- | --- | ---: | ---: | ---: | ---: | ---: |"]
        for (model, mode, peak), group in timings.items():
            times = [r["duration_s"] for r in group if r.get("visible_final") and r.get("duration_s") is not None]
            median = amount(statistics.median(times)) if times else "—"
            lines.append(f"| {md(MODEL_NAMES.get(model, model))} | {md(TIMING_NAMES[mode])} | "
                         f"{amount(peak)} | {len(group)} | {sum(bool(r.get('visible_final')) for r in group)} | {median} | "
                         f"{amount(sum_known(r.get('agent_overlap_s') for r in group))} |")
    reasoning_counts = []
    for model in dict.fromkeys(row["model"] for row in rows):
        group = [r for r in rows if r["model"] == model]
        reasoning_total = sum_known(r.get("reasoning_tokens_recorded") for r in group)
        receipts = sum_known(r.get("reasoning_usage_receipts") for r in group)
        usage_receipts = sum_known(r.get("requests_with_usage") for r in group)
        if usage_receipts:
            label = MODEL_NAMES.get(model, model)
            observed = f"{amount(receipts)}/{amount(usage_receipts)} квитанций"
            if reasoning_total is None:
                reasoning_counts.append(f"{label} — счётчик отсутствует ({observed})")
            else:
                reasoning_counts.append(f"{label} — {amount(reasoning_total)} токенов ({observed})")
    if reasoning_counts:
        lines += ["", "Отдельный счётчик reasoning_tokens доступен только в части ответов API. "
                  + ". ".join(reasoning_counts) + ". Отсутствующий счётчик означает неизвестное число, "
                  "а имеющиеся токены уже входят в заявленный выход модели."]
    giga, deepseek = MODEL_NAMES.keys()
    simultaneous = defaultdict(list)
    for (family, case, agent, reasoning, _), pair in paired.items():
        if giga in pair and deepseek in pair:
            left, right = pair[giga], pair[deepseek]
            if left.get("visible_final") and right.get("visible_final"):
                left_mode, right_mode = left.get("timing_mode", "unknown"), right.get("timing_mode", "unknown")
                condition = left_mode if left_mode == right_mode else "mixed"
                simultaneous[(family, case, agent, reasoning, condition,
                              left.get("parallelism_observed"), right.get("parallelism_observed"))].append((left, right))
    if simultaneous:
        def paired_medians(group, metric, available):
            values = [(pair[0].get(metric), pair[1].get(metric)) for pair in group if all(
                available(r) and number(r.get(metric)) is not None for r in pair)]
            if not values:
                return "—"
            first, second = zip(*values)
            return f"{amount(statistics.median(first))} / {amount(statistics.median(second))} ({len(values)})"

        lines += ["", "### Время и объём токенов при одинаковых условиях", "",
                  "Медианы рассчитаны по совпадающим парам с финальным ответом обеих моделей. "
                  "В каждой ячейке указаны GigaChat / DeepSeek и число пар в скобках. "
                  "Вход и выход учитываются при наличии счётчиков у обеих моделей.", "",
                  "Последовательные, одновременные и смешанные прогоны показаны отдельными строками.", "",
                  "| Кейс | Оболочка | Reasoning | Условия | Пик параллельности | Секунды | Вход с кешем | Выход |",
                  "| --- | --- | --- | --- | --- | ---: | ---: | ---: |"]
        for (family, case, agent, reasoning, condition, left_peak, right_peak), group in simultaneous.items():
            title = FAMILIES.get(family, family) + (f" / {case}" if family != case else "")
            values = (paired_medians(group, "duration_s", lambda r: True),
                      paired_medians(group, "input_tokens_total", lambda r: r.get("input_counters_available") is True),
                      paired_medians(group, "output_tokens_recorded", lambda r: r.get("usage_complete") is True))
            lines.append(f"| {md(title)} | {md(agent)} | {'on' if reasoning else 'off'} | {md(TIMING_NAMES[condition])} | "
                         f"{amount(left_peak)} / {amount(right_peak)} | "
                         + " | ".join(values) + " |")
    if previous_count:
        lines += ["", "## Технические эпизоды до независимых перезапусков", "",
                  "Эти расходы сохранены как часть фактического эксперимента. "
                  "Качество рабочего результата, время и токены итогового сравнения взяты из новых запусков.", "",
                  "| Модель | Эпизоды | Время, с | Подготовка и работа, с | Запросы | Вход с кешем | Выход |",
                  "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
        for model in dict.fromkeys(r["model"] for r in rows):
            group = [r for r in rows if r["model"] == model and r.get("previous_technical_episode_count", 0)]
            if not group:
                continue
            values = [sum_known(r.get(name) for r in group) for name in ("previous_technical_episode_count",
                      "previous_duration_s", "previous_elapsed_with_setup_s", "previous_model_requests",
                      "previous_input_tokens_total", "previous_output_tokens_recorded")]
            lines.append(f"| {md(MODEL_NAMES.get(model, model))} | " + " | ".join(amount(v) for v in values) + " |")
        lines += ["", "| Модель | Задача | Оболочка | Повтор | Исход | Оценка артефакта | Запросы | HTTP / length | Материалы |",
                  "| --- | --- | --- | ---: | --- | --- | ---: | --- | --- |"]
        for row in rows:
            for episode in json.loads(row.get("previous_technical_episodes") or "[]"):
                path = attempt_path(run, episode["attempt"])
                candidates = (("result.json", "Результат"), ("execution.json", "Исход запуска"),
                              ("session.tar.gz", "Сессия"), ("model.raw.jsonl.gz", "Трасса"))
                evidence = [link(path / name, label, run) for name, label in candidates
                            if path and (path / name).is_file()]
                outcome = episode["status"] or "unknown"
                if episode.get("interruption"):
                    outcome += "/" + str(episode["interruption"])
                values = (MODEL_NAMES.get(row["model"], row["model"]), row["case_id"], row["agent"], row["repeat"],
                          outcome, episode["evaluation"], amount(episode["model_requests"]),
                          f"{amount(episode['http_error_responses'])}/{amount(episode['length_finishes'])}",
                          " · ".join(evidence) or (path.name if path else "—"))
                lines.append("| " + " | ".join(map(md, values)) + " |")
        lines += ["", "В CSV строки сравнения содержат исходные ссылки и счётчики в полях `previous_*`, "
                  "а полный расход эксперимента — в `all_*`. Прежние оценки сохранены в `previous_technical_episodes`."]
    if prestart_count:
        lines += ["", "## Технические события до запуска агента", "",
                  "Эти записи сохраняют затраты времени на подготовку. "
                  "В счётчики запусков модели и технических перезапусков они не входят.", "",
                  "| Модель | Задача | Оболочка | Повтор | Исход | Время подготовки, с | Запросы | Вход / выход | Материалы |",
                  "| --- | --- | --- | ---: | --- | ---: | ---: | --- | --- |"]
        for row in rows:
            for event in json.loads(row.get("prestart_episodes") or "[]"):
                path = attempt_path(run, event["attempt"])
                candidates = (("result.json", "Результат"), ("settings.json", "Условия"),
                              ("execution.json", "Исход запуска"))
                evidence = [link(path / name, label, run) for name, label in candidates
                            if path and (path / name).is_file()]
                values = (MODEL_NAMES.get(row["model"], row["model"]), row["case_id"], row["agent"], row["repeat"],
                          event["status"], amount(event["elapsed_with_setup_s"]), amount(event["model_requests"]),
                          f"{amount(event['input_tokens_total'])}/{amount(event['output_tokens_recorded'])}",
                          " · ".join(evidence) or (path.name if path else "—"))
                lines.append("| " + " | ".join(map(md, values)) + " |")
    lines += ["", "## Квота OpenCode Go", ""]
    before_path, after_path = run / "go-usage-before.json", run / "go-usage-after.json"
    before = optional_json(before_path, warnings)
    after = optional_json(after_path, warnings)
    if before or after:
        def snapshot_time(path, value):
            return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(timespec="seconds") if value else "нет снимка"

        lines += [f"Начальный снимок — {snapshot_time(before_path, before)}. "
                  f"Последний сохранённый снимок после остановки — {snapshot_time(after_path, after)}. "
                  "Во время продолжения серии этот снимок может отставать от новых ответов API.", "",
                  "| Период | До, % | Последний снимок, % | Сброс в последнем снимке | Состояние |",
                  "| --- | ---: | ---: | --- | --- |"]
        names = {"rolling": "5 часов", "weekly": "Неделя", "monthly": "Месяц"}
        for field, label in names.items():
            initial, final = before.get(field, {}), after.get(field, {})
            lines.append(f"| {label} | {amount(initial.get('percent'))} | {amount(final.get('percent'))} | "
                         f"{md(final.get('resetsAt', '—'))} | {md(final.get('status', '—'))} |")
        lines += ["", "Проценты отражают использованную долю квоты подписки в соответствующий момент. "
                  "При сбросе окна показания меняются независимо от числа запросов в этой серии."]
    else:
        lines.append("Показания квоты пока отсутствуют.")
    go = [r for r in rows if r["model"] == "deepseek-v4.1-flash"]
    costs = {k: sum_known(r.get(f"all_{k}") for r in go) for k in (
        "go_cost_usd_recorded", "go_list_cost_usd_recorded", "go_allowance_usd_recorded", "go_billing_receipts")}
    sources = Counter()
    for row in go:
        if row.get("all_go_billing_sources"):
            sources.update(json.loads(row["all_go_billing_sources"]))
    if sources:
        def dollar(value):
            return "—" if value is None else f"${value:.6f}"
        lines += ["", "Суммы по полученным счётчикам всех ответов Go основной серии, включая предыдущие технические эпизоды.",
                  "", "| Источники оплаты, запросов | cost (списание) | list_cost | allowance (из квоты) | Квитанции со стоимостью |",
                  "| --- | ---: | ---: | ---: | ---: |",
                  "| " + " | ".join((md(", ".join(f"{name} {count}" for name, count in sorted(sources.items()))),
                      dollar(costs["go_cost_usd_recorded"]), dollar(costs["go_list_cost_usd_recorded"]),
                      dollar(costs["go_allowance_usd_recorded"]), amount(costs["go_billing_receipts"]))) + " |",
                  "", "cost отражает заявленное списание с баланса в долларах. list_cost составляет стоимость "
                  "по прейскуранту, allowance показывает расход долларовой квоты подписки. "
                  "Суммы ограничены запросами с доступными счётчиками и сверяются с показаниями квоты. "
                  "[Документация OpenCode](https://opencode.ai/docs/console/api/inference#cost)"]
        if previous_count:
            previous_costs = {key: sum_known(r.get(f"previous_{key}") for r in go) for key in costs}
            if previous_costs["go_billing_receipts"] is not None:
                lines += ["", "Из этой суммы на Go до независимых перезапусков приходится "
                          f"{dollar(previous_costs['go_cost_usd_recorded'])} списаний, "
                          f"{dollar(previous_costs['go_list_cost_usd_recorded'])} по прейскуранту и "
                          f"{dollar(previous_costs['go_allowance_usd_recorded'])} из квоты. "
                          f"Квитанции со стоимостью — {amount(previous_costs['go_billing_receipts'])}."]
    if shelf["unconfirmed_mode"] or shelf["excluded_scope"]:
        lines += ["", "## Условия вне исполнимого объёма", ""]
        if shelf["unconfirmed_mode"]:
            excluded_modes = Counter("on" if r["reasoning"] else "off" for r in rows
                                     if r["eligibility"] == "unconfirmed_mode")
            lines.append("Общий профиль API пока не подтверждён для " + ", ".join(
                f"reasoning={mode} ({count} ячеек)" for mode, count in sorted(excluded_modes.items())) + ".")
        if shelf["excluded_scope"]:
            excluded_cases = Counter(r["case_id"] for r in rows if r["eligibility"] == "excluded_scope")
            lines.append("Из области исполнимого теста исключены задачи " + ", ".join(
                f"{case} (число ячеек — {count})" for case, count in sorted(excluded_cases.items())) + ".")
        lines.append("Для каждой исходной ячейки причина указана в поле eligibility файла measurements.csv.")
    suspended = [(r, r["status"]) for r in rows
                 if r["status"] in ("quota_checkpoint", "global_budget_checkpoint", "suspended")]
    if suspended:
        lines += ["", "## Сохранённые точки продолжения", "",
                  "| Модель | Кейс | Оболочка | Reasoning | Повтор | Причина |",
                  "| --- | --- | --- | --- | --- | --- |"]
        for row, reason in suspended:
            lines.append("| " + " | ".join(map(md, (MODEL_NAMES.get(row["model"], row["model"]),
                         row["case_id"], row["agent"], "on" if row["reasoning"] else "off", row["repeat"],
                         reason))) + " |")
    lines += ["", "## Материалы для проверки", "",
              "Записки BI проверяются по рубрике с сохранением отдельных рецензий Codex. "
              "Визуальную часть фронтенда оценивает автор. "
              "Ссылки ведут к сохранённым артефактам попыток.", "",
              "| Модель | Кейс | Оболочка | Reasoning | Повтор | Записка / функциональность | Артефакты |",
              "| --- | --- | --- | --- | ---: | --- | --- |"]
    for row in rows:
        if row["family"] not in ("bi", "frontend"):
            continue
        path = attempt_path(run, row.get("last_attempt"))
        if path is None:
            continue
        verdict = row.get("memo_review") if row["family"] == "bi" else row.get("functional_review")
        if row["family"] == "frontend" and row.get("frontend_checks_passed") is not None:
            verdict = (f"{verdict} ({amount(row.get('frontend_checks_passed'))} пройдены, "
                       f"{amount(row.get('frontend_checks_failed'))} ошибки, "
                       f"{amount(row.get('frontend_checks_unverified'))} без оценки)")
        artifacts = []
        samples = (("bi-assessment.json", "Сверка и записка"),
                   ("bi-memo-review.json", "Рецензия записки")) if row["family"] == "bi" else (
            ("browser/desktop.png", "Десктоп"), ("browser/mobile.png", "Телефон"),
            ("browser/walkthrough.webm", "Видео"), ("browser.json", "Проверка браузера"),
            ("frontend-review.json", "Функциональные проверки"))
        for name, label in (*samples, ("session.tar.gz", "Сессия")):
            target = path / name
            if target.is_file():
                artifacts.append(link(target, label, run))
        directory = row.get("frontend_review_directory")
        if row["family"] == "frontend" and directory:
            for name, label in (("desktop.png", "Проверка десктопа"), ("mobile.png", "Проверка телефона"),
                                ("workflow-results.json", "Квитанция браузера"), ("manual-functional-diagnosis.json", "Разбор ошибки")):
                target = path / directory / name
                if target.is_file():
                    artifacts.append(link(target, label, run))
        lines.append("| " + " | ".join(map(md, (
            MODEL_NAMES.get(row["model"], row["model"]), row["case_id"], row["agent"],
            "on" if row["reasoning"] else "off", row["repeat"], verdict or "ожидается",
            " · ".join(artifacts) or "—",
        ))) + " |")
    lines += ["", "[Измерения по всем попыткам](measurements.csv)", ""]
    if warnings:
        lines += ["## Замечания к полноте журнала", "", *[f"- {md(note)}" for note in warnings], ""]
    return "\n".join(lines)


def atomic(path, produce):
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="", dir=path.parent,
                                     delete=False) as output:
        produce(output)
        temporary = Path(output.name)
    temporary.replace(path)


def write(run, plan=None):
    run = Path(run).resolve()
    run.mkdir(parents=True, exist_ok=True)
    warnings = []
    grouped = defaultdict(list)
    cells = {}
    modes = optional_json(run / "provider-profiles.json", warnings).get("common_reasoning_modes")
    available_modes = set(modes) if isinstance(modes, list) and all(type(mode) is bool for mode in modes) else None
    for row in plan_rows(run, plan):
        identity = key(row)
        if identity in cells:
            raise ValueError("Duplicate planned comparison cell")
        cells[identity] = True
    for row in episodes(run / "episodes.jsonl", warnings):
        identity = key(row)
        cells.setdefault(identity, False)
        grouped[identity].append(enrich(row, run, warnings))
    mark_parallelism([row for group in grouped.values() for row in group])
    rows = [combine(identity, planned, grouped[identity], available_modes) for identity, planned in cells.items()]

    def csv_output(output):
        writer = csv.DictWriter(output, fieldnames=COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)

    atomic(run / "measurements.csv", csv_output)
    content = render(run, rows, warnings)
    atomic(run / "report.md", lambda output: output.write(content))
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    args = parser.parse_args()
    write(args.run)


if __name__ == "__main__":
    main()
