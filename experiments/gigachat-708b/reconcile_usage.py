"""Account for relay receipts appended after an episode's immutable result was saved."""

import argparse
import hashlib
import json
from pathlib import Path

from attempt import USAGE_FIELDS, score


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def reconciliation(path, cutoff):
    result = json.loads((path / "result.json").read_bytes())
    starts, prefix, late = {}, [], []
    for line in (path / "model.jsonl").read_text().splitlines():
        event = json.loads(line)
        if event["event"] == "start":
            instant = starts[event["id"]] = event["time"]
        else:
            instant = starts[event["id"]] + event["elapsed_s"]
        if instant > cutoff:
            late.append({"id": event["id"], "event": event["event"], "unix": instant, "status": event.get("status")})
        elif late:
            raise ValueError("The original measurements do not correspond to a contiguous trace prefix")
        else:
            prefix.append(event)
    if not late:
        raise ValueError("No late relay event is present")
    measured = score(path, write=False, events=prefix)
    original = {k: result[k] for k in USAGE_FIELDS}
    if {k: measured[k] for k in USAGE_FIELDS} != original:
        raise ValueError("Original result cannot be reconstructed at its recorded cutoff")
    complete = score(path, write=False)
    return {"result_sha256": digest(path / "result.json"), "trace_sha256": digest(path / "model.jsonl"),
            "result_recorded_unix": cutoff, "original_event_count": len(prefix), "late_events": late,
            "original_usage": original, "final_usage": {k: complete[k] for k in USAGE_FIELDS}}


def verify(path):
    saved = json.loads((path / "usage-reconciliation.json").read_bytes())
    if saved != reconciliation(path, saved["result_recorded_unix"]):
        raise ValueError("The late-receipt reconciliation differs from the original evidence")
    return saved


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("attempt", type=Path)
    path = args.parse_args().attempt.resolve()
    target = path / "usage-reconciliation.json"
    if not target.exists():
        data = reconciliation(path, (path / "result.json").stat().st_mtime)
        with target.open("x") as out:
            out.write(json.dumps(data, indent=2) + "\n")
    print(f"Verified {len(verify(path)['late_events'])} late relay event(s) for {path.name}.")
