"""Collect all suite outcomes without replacing the recorded attempt scores."""

import argparse
import csv
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runner"))
from run import json_file
from score import OBJECT_FIELDS, score


def collect(folder):
    rows = []
    for series in sorted(folder.glob("runs/*/series.json")):
        for receipt in json.loads(series.read_text()):
            if receipt["phase"] != "bi":
                continue
            attempt = Path(receipt["attempt"]) if receipt.get("attempt") else None
            row = {key: value for key, value in receipt.items() if key not in OBJECT_FIELDS}
            row["series"] = series.parent.name
            if attempt:
                measured = score(attempt, write=False)
                row.update({key: value for key, value in measured.items() if key not in OBJECT_FIELDS})
                row["explanation_criteria"] = str(folder / "cases" / f"{row['case_id']}.json")
            rows.append(row)
    json_file(folder / "outcomes.json", rows)
    if rows:
        columns = list(dict.fromkeys(key for row in rows for key in row))
        with (folder / "outcomes.csv").open("w", newline="") as output:
            writer = csv.DictWriter(output, fieldnames=columns, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    rows = collect(args.folder)
    print(json.dumps({"outcomes": len(rows), "file": str(args.folder / "outcomes.csv")}))


if __name__ == "__main__":
    main()
