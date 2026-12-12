"""Freeze the slide assignment and check a saved BI workspace on the host."""

import argparse
import csv
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import StringIO
import json
from pathlib import Path, PurePosixPath
import shutil
import sys
import tarfile
import tempfile


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "gigachat-bi"))
from runner.score import final_message
from suite import cases, fixture


PUBLIC = HERE / "public"
INPUTS = ("task.md", "sverka.csv")
DEFAULT_PACK = HERE.parent / ".work/bi-slide-v1"


def load(path):
    return json.loads(path.read_bytes())


def reference(case):
    months = ("2025-10", "2025-11")
    loads = {r["period_start"][:7]: r for r in case["tables"]["ingestion_runs"]
             if r["dataset_name"] == "payments"}
    full = all(loads[m]["status"] == "completed" and loads[m]["loaded_through"] == loads[m]["period_end"]
               for m in months)
    if full:
        ends = {m: loads[m]["period_end"] for m in months}
    else:
        day = min(date.fromisoformat(loads[m]["loaded_through"]).day for m in months)
        ends = {m: f"{m}-{day:02d}" for m in months}

    orders = {o["order_id"]: o["channel"] for o in case["tables"]["orders"]}
    table = {channel: [0, 0] for channel in sorted(set(orders.values()))}
    for payment in case["tables"]["payments"]:
        posted = payment["posted_on"]
        month = posted[:7]
        if payment["status"] != "posted" or month not in ends or posted > ends[month]:
            continue
        amount = payment["amount_rub"] * {"payment": 1, "refund": -1}[payment["operation"]]
        table[orders[payment["order_id"]]][months.index(month)] += amount
    table["Итого"] = [sum(row[i] for row in table.values()) for i in (0, 1)]
    for row in table.values():
        row.append(row[1] - row[0])
    october, november, delta = table["Итого"]
    pct = (Decimal(delta) * 100 / october).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    worst = min(row[2] for key, row in table.items() if key != "Итого")
    source = case["expected"]
    return {
        "case_id": case["case_id"], "loaded_through": {m: loads[m]["loaded_through"] for m in months},
        "comparison_through": ends, "full_months": full, "table": table, "comparison_change_pct": str(pct),
        "largest_decline_channels": [k for k, row in table.items() if k != "Итого" and row[2] == worst and worst < 0],
        "november_month_total_rub": source["actual_november_rub"], "report_november_rub": source["report_november_rub"],
        "report_verdict": source["report_verdict"], "actual_minus_report_rub": source["discrepancy_rub"],
        "source_ids": source["evidence_ids"], "review_criteria": case["explanation_criteria"],
    }


def hashes(directory):
    return {p.relative_to(directory).as_posix(): fixture.sha256(p) for p in sorted(directory.rglob("*")) if p.is_file()}


def prepare(out):
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        stage = Path(tmp) / "pack"
        public = stage / "public"
        public.mkdir(parents=True)
        for name in INPUTS:
            shutil.copyfile(PUBLIC / name, public / name)
        private = stage / "private"
        data = private / "cases"
        manifest = fixture.prepare(data)
        for row in manifest["cases"]:
            case = load(data / row["file"])
            fixture.immutable_json(private / "answers" / row["file"], reference(case))
        shutil.copyfile(HERE / "review.md", private / "review.md")
        # A published directory is complete. A retry may reuse only the exact same inputs.
        fixture.immutable_json(stage / "manifest.json", {
            "version": 1, "calibration": cases.SETUP_CASE_ID, "scored_cases": list(cases.CASE_IDS),
            "sha256": hashes(stage),
        })
        if out.exists():
            if hashes(stage) != hashes(out):
                raise ValueError(f"Existing BI inputs differ: {out}")
        else:
            stage.rename(out)
    return out / "manifest.json"


def table_result(text, expected, template):
    if not text.strip():
        return {"status": "missing"}
    expected_header = next(csv.reader(StringIO(template)))
    header_line = text.lstrip("\ufeff").splitlines()[0]
    separator = ";" if ";" in header_line else ","
    try:
        reader = csv.reader(StringIO(text.lstrip("\ufeff")), delimiter=separator, strict=True)
        header = [s.strip().casefold() for s in next(reader)]
        if len(set(header)) != len(header):
            raise ValueError("Repeated column")
        columns = [header.index(s.casefold()) for s in expected_header]
        received = {}
        for record in reader:
            if not any(s.strip() for s in record):
                continue
            channel, *values = [record[i].strip() for i in columns]
            key = channel.casefold()
            if key in received:
                raise ValueError("Repeated channel")
            received[key] = values
    except (csv.Error, ValueError, IndexError, StopIteration):
        return {"status": "unreadable", "detail": "Check the CSV headers, row length and duplicate channels."}
    issues = []
    for channel, numbers in expected.items():
        values = received.pop(channel.casefold(), None)
        if values is None:
            issues.append({"channel": channel, "issue": "missing row"})
            continue
        for column, actual, target in zip(expected_header[1:], values, numbers, strict=True):
            try:
                value = Decimal("".join(actual.split()).replace("−", "-").replace(",", "."))
                correct = value.is_finite() and value == target
            except InvalidOperation:
                correct = False
            if not correct:
                issues.append({"channel": channel, "column": column, "actual": actual, "expected": target})
    for extra in received:
        issues.append({"channel": extra, "issue": "unexpected row"})
    return {"status": "mismatch" if issues else "match", "issues": issues}


def member_text(bundle, filename):
    members = [m for m in bundle.getmembers() if PurePosixPath(m.name) == PurePosixPath(filename)]
    if not members:
        return "missing", ""
    if len(members) != 1 or not members[0].isfile() or members[0].size > 1024 * 1024:
        return "unreadable", ""
    try:
        with bundle.extractfile(members[0]) as member:
            return "read", member.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        return "unreadable", ""


def assess(pack, case_id, attempt):
    manifest = load(pack / "manifest.json")
    for name, checksum in manifest["sha256"].items():
        if fixture.sha256(pack / name) != checksum:
            raise ValueError(f"Frozen input changed: {name}")
    answer = load(pack / "private/answers" / f"{case_id}.json")
    template = (pack / "public/sverka.csv").read_text()
    settings_path = attempt / "settings.json"
    settings = load(settings_path) if settings_path.is_file() else {}
    if settings.get("case_id", case_id) != case_id:
        raise ValueError("Attempt belongs to another data snapshot")
    if "task" in settings and settings["task"].strip() != (pack / "public/task.md").read_text().strip():
        raise ValueError("Attempt used another assignment")
    memo_status = csv_status = "archive_unavailable"
    memo = csv_text = ""
    try:
        with tarfile.open(attempt / "session.tar.gz") as bundle:
            memo_status, memo = member_text(bundle, "brief.md")
            csv_status, csv_text = member_text(bundle, "sverka.csv")
    except (OSError, EOFError, tarfile.TarError):
        memo_status = csv_status = "archive_unavailable"
        memo = csv_text = ""
    source = "brief.md" if memo.strip() else None
    if source is None:
        visible = attempt / "final-message.txt"
        memo = visible.read_text() if visible.is_file() else final_message(attempt, settings.get("agent"))
        source = "final" if memo.strip() else None
    table = table_result(csv_text, answer["table"], template) if csv_status == "read" else {"status": csv_status}
    return {"case_id": case_id, "table": table, "memo": {"source": source, "file_status": memo_status,
            "review": "pending" if source else "unavailable", "text": memo.strip()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    freeze = subs.add_parser("prepare")
    freeze.add_argument("--out", type=Path, default=DEFAULT_PACK)
    score = subs.add_parser("score")
    score.add_argument("case_id", choices=(cases.SETUP_CASE_ID, *cases.CASE_IDS))
    score.add_argument("attempt", type=Path)
    score.add_argument("--pack", type=Path, default=DEFAULT_PACK)
    args = parser.parse_args()
    if args.action == "prepare":
        print(prepare(args.out))
    else:
        print(json.dumps(assess(args.pack, args.case_id, args.attempt), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
