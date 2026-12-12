"""Record a rubric-based reading of a real BI memo, with evidence tied to its receipt."""

import argparse
import hashlib
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parent
PACK = ROOT / ".work/bi-slide-v1"
CRITERIA = ("slide_figure", "channel_contribution", "report_decision", "next_step")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def digest(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def record(attempt, labels, *, pack=PACK):
    """Accept explicit reviewer labels and verbatim evidence. Perform no content grading."""
    attempt = Path(attempt).resolve()
    settings = read(attempt / "settings.json")
    case_id = settings["case_id"]
    if settings.get("mode") != "live" or settings.get("family") != "bi" or case_id not in ("case-01", "case-02", "case-03"):
        raise ValueError("Expected an actual scored BI attempt")
    receipt = attempt / "bi-assessment.json"
    memo = read(receipt)["memo"]
    if not memo.get("source") or not memo.get("text"):
        raise ValueError("The saved memo is unavailable")
    answers = pack / "private/answers" / f"{case_id}.json"
    if read(answers)["case_id"] != case_id or set(labels) != set(CRITERIA):
        raise ValueError("Expected the frozen case and all four rubric criteria")
    for name in CRITERIA:
        label = labels[name]
        if label.get("status") not in ("pass", "fail", "unverified") or not label.get("note"):
            raise ValueError(f"Missing reviewer verdict or note: {name}")
        evidence = label.get("evidence", [])
        if not isinstance(evidence, list) or any(not isinstance(q, str) or not q or q not in memo["text"] for q in evidence):
            raise ValueError(f"Evidence must be quoted verbatim from the saved memo: {name}")
        if label["status"] == "pass" and not evidence:
            raise ValueError(f"A positive verdict requires evidence: {name}")
    statuses = [labels[name]["status"] for name in CRITERIA]
    value = {
        "case_id": case_id, "reviewer": "Codex (rubric reading)", "source": memo["source"],
        "bi_assessment_sha256": digest(receipt), "answer_sha256": digest(answers),
        "rubric_sha256": digest(pack / "private/review.md"), "criteria": labels,
        "memo_review": "failed" if "fail" in statuses else
        "passed" if all(s == "pass" for s in statuses) else "pending",
    }
    target = attempt / "bi-memo-review.json"
    with target.open("x", encoding="utf-8") as out:
        json.dump(value, out, ensure_ascii=False, indent=2)
        out.write("\n")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("attempt", type=Path)
    parser.add_argument("labels", type=Path, help="JSON with explicitly assigned criterion verdicts, notes and quotes")
    parser.add_argument("--pack", type=Path, default=PACK)
    args = parser.parse_args()
    print(json.dumps(record(args.attempt, read(args.labels), pack=args.pack), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
