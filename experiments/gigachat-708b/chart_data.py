"""Rebuild plotting data from the audited final export. No inference is involved."""

import csv
import hashlib
import json
import math
from pathlib import Path
from statistics import median

from hosted_gateway import DEEPSEEK, GIGA


MODELS = {GIGA: "GigaChat 4 708B", DEEPSEEK: "DeepSeek V4.1 Flash 1017"}
SHELLS = {"pi": "Pi", "opencode": "OpenCode", "dsh": "DeepSeek Harness"}
PRACTICE = {
    "case-01": "Ошибка в отчёте",
    "case-02": "Снижение поступлений",
    "case-03": "Неполный месяц",
    "ticket_history": "История заявок",
    "frontend": "Панель заявок",
}
CASES = {**PRACTICE, "swe": "SWE-rebench"}
BI_CHECKS = {
    "numbers": "Все 12 сумм верны",
    "csv": "Сверка CSV пройдена",
    "memo": "Записка принята",
    "both": "Сверка и записка приняты",
}
PHASES = {"comparison": "Итоговые прогоны", "technical": "Технические попытки"}


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fmt(value, places=0, trim=True):
    """Russian decimal notation for labels. Rounding happens only for display."""
    whole, _, fraction = f"{value:,.{places}f}".partition(".")
    if trim:
        fraction = fraction.rstrip("0")
    return whole.replace(",", " ") + ("," + fraction if fraction else "")


def read_number(row, field):
    value = float(row[field])
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{row['attempt_id']}: invalid {field}")
    return value


def token_median(group, field, availability):
    values = [read_number(r, field) for r in group if r[availability] == "True" and r[field] != ""]
    return {"median": median(values) if values else None, "measured": len(values)}


def group_stats(group):
    return {
        "n": len(group),
        "passed": sum(r["outcome"] == "passed" for r in group),
        "input": token_median(group, "input_tokens_total", "input_counters_available"),
        "output": token_median(group, "output_tokens_recorded", "usage_complete"),
        "seconds": median(read_number(r, "duration_s") for r in group),
        "requests": median(read_number(r, "model_requests") for r in group),
    }


def validate_conditions(rows, summary):
    expected = {(m, c, a, str(i)) for m in MODELS for c in PRACTICE for a in SHELLS for i in (1, 2)}
    expected.update((m, c, "opencode", "1") for m in MODELS for c in summary["swe_instances"])
    actual = {(r["model"], r["case_id"], r["agent"], r["repeat"]) for r in rows}
    if (len(rows) != 64 or len(actual) != 64 or actual != expected
            or len({r["attempt_id"] for r in rows}) != len(rows)):
        raise ValueError("Expected the 60 balanced practical conditions and four SWE runs")
    for r in rows:
        family = "bi" if r["case_id"].startswith("case-") else r["case_id"]
        if r["case_id"] in summary["swe_instances"]:
            family = "swe"
        if r["outcome"] not in {"passed", "failed"} or r["reasoning"] != "True" or r["family"] != family:
            raise ValueError(f"Unexpected protocol or outcome for {r['attempt_id']}")


def bi_results(rows, reviews):
    # Post-hoc numeric checks supplement only the final files the CSV importer rejected.
    unreadable = {r["attempt_id"]: r for r in rows if r["family"] == "bi" and r["table_status"] == "unreadable"}
    by_id = {r["attempt_id"]: r for r in reviews}
    if len(by_id) != len(reviews) or set(by_id) != set(unreadable):
        raise ValueError("Supplemental BI review does not cover the same final unreadable CSVs")
    for ident, review in by_id.items():
        original = unreadable[ident]
        if (review["model"] != original["model"] or review["case_id"] != original["case_id"]
                or review["expected_values"] != 12 or not 0 <= review["matching_values"] <= 12):
            raise ValueError(f"Unmatched supplemental BI review: {ident}")
    results = {}
    for model in MODELS:
        group = [r for r in rows if r["model"] == model and r["family"] == "bi"]
        csv_pass = sum(r["table_status"] == "match" for r in group)
        recovered_numbers = sum(r["model"] == model and r["matching_values"] == 12 for r in reviews)
        both = sum(r["table_status"] == "match" and r["memo_review"] == "passed" for r in group)
        if both != sum(r["outcome"] == "passed" for r in group):
            raise ValueError("BI table/memo checks disagree with the final verdict")
        results[model] = {"n": len(group), "numbers": csv_pass + recovered_numbers, "csv": csv_pass,
                          "memo": sum(r["memo_review"] == "passed" for r in group), "both": both}
    return results


def resource_totals(rows, summary):
    result = {}
    for phase in PHASES:
        prefix = "" if phase == "comparison" else "technical_"
        result[phase] = {}
        for model in MODELS:
            group = [r for r in rows if r["model"] == model]
            seconds_field, requests_field = prefix + "duration_s", prefix + "model_requests"
            seconds = math.fsum(read_number(r, seconds_field) for r in group if r[seconds_field])
            requests = sum(int(r[requests_field]) for r in group if r[requests_field])
            if requests != summary["expenses"][model][phase]["model_requests"]:
                raise ValueError("Request count differs from the verified expense summary")
            result[phase][model] = {"seconds": seconds, "requests": requests}
    summed_seconds = sum(item["seconds"] for phase in result.values() for item in phase.values())
    if not math.isclose(summed_seconds, summary["concurrency"]["summed_agent_seconds"], abs_tol=0.01):
        raise ValueError("Agent durations do not reconcile across the two phases")
    return result


def snapshot(directory: Path):
    table, metadata = directory / "measurements.csv", directory / "summary.json"
    summary = json.loads(metadata.read_text())
    if sha(table) != summary["provenance"]["exported_csv_sha256"]:
        raise ValueError("Measurement CSV differs from its final audit")
    with table.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    validate_conditions(rows, summary)
    practical = [r for r in rows if r["family"] != "swe"]
    cases = {}
    for case in CASES:
        group = [r for r in rows if r["case_id"] == case or r["family"] == case]
        cases[case] = {m: group_stats([r for r in group if r["model"] == m]) for m in MODELS}
    shells = {}
    for agent in SHELLS:
        shells[agent] = {}
        for model in MODELS:
            group = [r for r in practical if r["agent"] == agent and r["model"] == model]
            cells = {}
            for case in PRACTICE:
                cell = [r for r in group if r["case_id"] == case]
                cells[case] = group_stats(cell)
            shells[agent][model] = {
                **group_stats(group), "cells": cells,
                "runs": [{"id": r["attempt_id"], "case": r["case_id"], "repeat": int(r["repeat"]),
                          "seconds": read_number(r, "duration_s"), "requests": int(r["model_requests"])} for r in group],
            }
    return {
        "sources_sha256": {p.name: sha(p) for p in (table, metadata)},
        "conditions": {"final": len(rows), "practice": len(practical), "swe": len(rows) - len(practical)},
        "cases": cases, "shells": shells,
        "bi": bi_results(rows, summary["supplemental_bi_numbers"]),
        "resources": resource_totals(rows, summary),
        "cache_breakdown_omitted": {m: sum(int(r["cache_details_omitted"]) for r in rows if r["model"] == m)
                                    for m in MODELS},
        "included_requests": {m: sum(int(r["model_requests"]) for r in rows if r["model"] == m) for m in MODELS},
    }
