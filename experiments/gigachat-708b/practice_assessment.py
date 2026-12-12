"""Read genuine receipts of the additional practical attempts; never score by inference."""

import argparse
import csv
from decimal import Decimal, InvalidOperation
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import tarfile

from bi.casepack import assess
from bi_memo_review import CRITERIA as BI_CRITERIA, PACK
from review_frontend import CRITERIA as FRONTEND_CRITERIA
from verify_series import archive_details, remaining_evaluation, rubric_counts, sha

IDENTITY = ("model", "agent", "family", "case_id", "reasoning", "repeat")
CASES = {"bi": {"case-01", "case-02", "case-03"},
         "ticket_history": {"ticket_history"}, "frontend": {"frontend"}}


def read(path):
    return json.loads(path.read_bytes())


def identity(attempt):
    settings = read(attempt / "settings.json")
    repeat, series = settings.get("repeat"), settings.get("series")
    additional = re.fullmatch(r"practice-extra-r([1-9][0-9]+)", series) if isinstance(series, str) else None
    extra_series = isinstance(series, str) and series.startswith(("practice-extra-", "swe-extra-"))
    valid_repeat = (type(repeat) is int and ((not extra_series and 3 <= repeat <= 10)
                    or (additional is not None and repeat >= 11 and int(additional[1]) == repeat)))
    if (settings.get("family") not in CASES
            or settings.get("case_id") not in CASES[settings["family"]]
            or settings.get("mode") != "live"
            or not valid_repeat):
        raise ValueError("Expected a live practical attempt, repeat 3..10 or a matching practice-extra-rNN series")
    result = read(attempt / "result.json")
    if any(settings[key] != result.get(key) for key in IDENTITY) or (additional and result.get("series") != series):
        raise ValueError("Attempt result differs from frozen settings")
    return settings, result


def verify_archive(attempt, result):
    if result.get("session_verified") is not True:
        return None
    receipt = read(attempt / "session.json")
    digest = sha(attempt / "session.tar.gz")
    if digest != receipt["sha256"]:
        raise ValueError("Session checksum mismatch")
    return {"session_sha256": digest, "workspace_sources_sha256": archive_details(attempt, receipt)}


def check_memo_quotes(assessment, labels):
    text = assessment["memo"]["text"]
    for criterion in BI_CRITERIA:
        label = labels[criterion]
        evidence = label.get("evidence", [])
        if not label.get("note") or not isinstance(evidence, list):
            raise ValueError("The BI reviewer omitted their evidence or rationale")
        if label.get("status") == "pass" and not evidence:
            raise ValueError("A passing criterion must cite the memo")
        if any(not isinstance(q, str) or not q or q not in text for q in evidence):
            raise ValueError("A BI review quotation differs from the actual memo")


def inspect_attempt(attempt):
    """Return recorded quality evidence, integrity findings, and pending review work.

    Uses the same evaluator/archive checks as the first series. No model calls,
    test execution, or changes to an attempt are made by this function.
    """
    attempt = Path(attempt).resolve()
    settings, result = identity(attempt)
    archive = verify_archive(attempt, result)
    summary = {key: settings[key] for key in IDENTITY}
    summary.update(attempt=attempt.name, execution_status=result.get("status"),
                   archive_verified=archive is not None, artifacts={}, checks={})
    if archive is None:
        summary["pending"] = ["session archive unavailable"]
        return summary
    evidence = dict(archive)
    row = dict(result)
    family = settings["family"]
    pending = []
    if family == "bi":
        receipt_path = attempt / "bi-assessment.json"
        if receipt_path.is_file():
            receipt = read(receipt_path)
            summary["artifacts"][receipt_path.name] = sha(receipt_path)
            row["table_status"] = receipt["table"]["status"]
            summary["checks"]["table_status"] = row["table_status"]
            memo = receipt["memo"]
            row["memo_review"] = memo["review"]
            summary["checks"]["memo_source"] = memo.get("source")
            review_path = attempt / "bi-memo-review.json"
            if review_path.is_file():
                labels = read(review_path)
                check_memo_quotes(receipt, labels["criteria"])
                _, verdict = rubric_counts(labels, BI_CRITERIA)
                row["memo_review"] = verdict
                summary["artifacts"][review_path.name] = sha(review_path)
                summary["checks"]["memo_criteria"] = labels["criteria"]
            elif memo.get("source") and memo.get("text"):
                pending.append("BI memo needs independent rubric reading")
            else:
                summary["checks"]["memo_review"] = "unavailable"
            summary["checks"]["memo_review"] = row["memo_review"]
            supplementary = attempt / "bi-table-review.json"
            if row["table_status"] == "unreadable":
                if supplementary.is_file():
                    supplement = read(supplementary)
                    reference = PACK / "private/answers" / (settings["case_id"] + ".json")
                    if (supplement.get("source_sha256") != archive["workspace_sources_sha256"].get("sverka.csv")
                            or supplement.get("bi_assessment_sha256") != sha(receipt_path)
                            or supplement.get("reference_sha256") != sha(reference)):
                        raise ValueError("Supplementary table review does not match the saved source")
                    expected = read(reference)["table"]
                    same = 0
                    for channel, values in expected.items():
                        observed = supplement["rows"][channel]
                        flags = [a == b for a, b in zip(observed["actual"], values, strict=True)]
                        if observed["expected"] != values or observed["equal"] != flags:
                            raise ValueError("Supplementary table review disagrees with frozen values")
                        same += sum(flags)
                    if same != supplement["matched_cells"] or supplement["compared_cells"] != 12:
                        raise ValueError("Supplementary table cell totals disagree")
                    summary["artifacts"][supplementary.name] = sha(supplementary)
                    summary["checks"]["csv_matched_cells"] = same
                else:
                    pending.append("Optional supplemental review of unreadable CSV")
    elif family == "ticket_history":
        receipt_path = attempt / "history-results.json"
        if receipt_path.is_file():
            receipt = read(receipt_path)
            summary["artifacts"][receipt_path.name] = sha(receipt_path)
            for key in ("history_passed", "regression_passed", "tests_run", "failures", "errors", "returncode"):
                summary["checks"][key] = receipt.get(key)
            row["history_passed"] = receipt["history_passed"]
            row["regression_passed"] = receipt["regression_passed"]
            if receipt["tests_run"] != 9:
                pending.append("History test count differs from the frozen nine-test suite")
    else:
        summary["checks"]["build"] = result.get("build")
        summary["checks"]["browser_capture"] = result.get("browser_capture")
        receipt_path = attempt / "frontend-review.json"
        if receipt_path.is_file():
            receipt = read(receipt_path)
            _, verdict = rubric_counts(receipt, FRONTEND_CRITERIA)
            row["functional_review"] = verdict
            summary["checks"]["functional_review"] = verdict
            summary["checks"]["criteria"] = receipt["criteria"]
            summary["artifacts"][receipt_path.name] = sha(receipt_path)
        elif result.get("build") == "passed":
            pending.append("Frontend needs an independent functional browser review")
        summary["checks"]["visual_grade"] = None
    reason = remaining_evaluation(row, attempt, evidence)
    if reason and reason not in pending:
        pending.append(reason)
    summary["pending"] = pending
    summary["verification_evidence"] = evidence
    return summary


def csv_rows(attempt):
    """Read the original attached CSV without extracting arbitrary archive paths."""
    with tarfile.open(attempt / "session.tar.gz") as bundle:
        members = [m for m in bundle.getmembers() if PurePosixPath(m.name) == PurePosixPath("sverka.csv")]
        if len(members) != 1 or not members[0].isfile() or members[0].size > 1024 * 1024:
            raise ValueError("The original CSV is absent or not a single readable file")
        with bundle.extractfile(members[0]) as source:
            return source.read()


def parse_value(value):
    try:
        parsed = Decimal("".join(value.split()).replace("−", "-").replace(",", "."))
    except InvalidOperation:
        return None
    if not parsed.is_finite() or parsed != parsed.to_integral_value():
        return None
    return int(parsed)


def record_table_reading(attempt, *, header_row, data_rows, reason, columns=(1, 2, 3, 4), delimiter=","):
    """Save explicit human mapping of malformed CSV cells; never modify the primary score.

    Row/column positions are 1-based CSV record positions, and all four channel
    rows must be mapped by the reviewer. A missing row may be explicitly None.
    """
    attempt = Path(attempt).resolve()
    settings, result = identity(attempt)
    if settings["family"] != "bi" or not reason.strip() or delimiter not in (",", ";"):
        raise ValueError("Expected a documented supplemental BI reading")
    if verify_archive(attempt, result) is None:
        raise ValueError("The original archive is unavailable")
    primary_path = attempt / "bi-assessment.json"
    primary = read(primary_path)
    if primary["table"]["status"] != "unreadable" or assess(PACK, settings["case_id"], attempt) != primary:
        raise ValueError("Supplemental reading requires the frozen unreadable verdict")
    reference = PACK / "private/answers" / (settings["case_id"] + ".json")
    expected = read(reference)["table"]
    raw = csv_rows(attempt)
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig")), delimiter=delimiter))
    if (set(data_rows) != set(expected) or len(columns) != 4 or len(set(columns)) != 4
            or any(type(c) is not int or c < 1 for c in columns)
            or type(header_row) is not int or not 1 <= header_row <= len(rows)):
        raise ValueError("Expected explicit header, column roles and all expected channels")
    selected = [n for n in data_rows.values() if n is not None]
    if (len(set(selected)) != len(selected)
            or any(type(n) is not int or not 1 <= n <= len(rows) or n == header_row for n in selected)):
        raise ValueError("Invalid or repeated data row positions")
    reviewed = {}
    for name, values in expected.items():
        index = data_rows[name]
        if index is None:
            actual = [None] * 3
        else:
            row = rows[index - 1]
            if max(columns) > len(row) or row[columns[0] - 1].strip().casefold() != name.casefold():
                raise ValueError(f"Explicit row/column mapping disagrees with channel {name}")
            actual = [parse_value(row[n - 1]) for n in columns[1:]]
        reviewed[name] = {"expected": values, "actual": actual,
                          "equal": [a == b for a, b in zip(actual, values, strict=True)]}
    receipt = {
        "kind": "supplemental_csv_reading", "reviewer": "Codex (artifact reading)",
        "primary_status": "unreadable", "primary_status_unchanged": True,
        "case_id": settings["case_id"], "source": "session.tar.gz:./sverka.csv",
        "source_sha256": hashlib.sha256(raw).hexdigest(), "bi_assessment_sha256": sha(primary_path),
        "reference_sha256": sha(reference), "reason": reason,
        "expected_header": next(csv.reader((PACK / "public/sverka.csv").read_text().splitlines())),
        "actual_header": rows[header_row - 1], "actual_header_line": header_row,
        "column_positions": list(columns), "data_row_positions": data_rows,
        "values_comparison_order": ["october_rub", "november_rub", "change_rub"],
        "rows": reviewed, "matched_cells": sum(sum(r["equal"]) for r in reviewed.values()),
        "compared_cells": 12,
    }
    with (attempt / "bi-table-review.json").open("x", encoding="utf-8") as output:
        json.dump(receipt, output, ensure_ascii=False, indent=2)
        output.write("\n")
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("attempt", type=Path)
    args = parser.parse_args()
    print(json.dumps(inspect_attempt(args.attempt), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
