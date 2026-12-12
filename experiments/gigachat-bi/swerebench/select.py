"""Recompute the frozen technical cohort using metadata only."""

import hashlib
import json
from pathlib import Path


SALT = "gigachat-swerebench-july2026-v1\n"


def ranked_candidates(rows):
    eligible = [row for row in rows if row.get("python_runtime")
                and row.get("architecture") == "amd64" and row.get("os") == "linux"
                and row.get("compressed_bytes", 2**60) <= 1024**3
                and row.get("official_verifier_present") and row.get("official_solution_present")]
    ordered = sorted(eligible, key=lambda row: hashlib.sha256((SALT + row["instance_id"]).encode()).hexdigest())
    seen, result = set(), []
    for row in ordered:
        repository = row["instance_id"].rsplit("-", 1)[0]
        if repository not in seen:
            seen.add(repository)
            result.append(row["instance_id"])
    return result


def main():
    root = Path(__file__).resolve().parent
    ranked = ranked_candidates(json.loads((root / "candidates.json").read_text()))
    selection = json.loads((root / "selection.json").read_text())
    actual = [row["instance_id"] for row in selection["selected"]]
    if actual != ranked[:3]:
        raise ValueError("The frozen cohort differs from the deterministic selection rule")
    print(json.dumps({"selected": actual, "reserve_order": ranked[3:]}, indent=2))


if __name__ == "__main__":
    main()
