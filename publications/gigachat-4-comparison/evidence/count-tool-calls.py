import csv
import collections
import gzip
import hashlib
import itertools
import json
import re
import statistics
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3] / "experiments/gigachat-708b"
CSV = ROOT / "results/practice-ten-practical/measurements.csv"
ATTEMPTS = ROOT / ".work/attempts"
OUT = Path(__file__).with_name("tool-calls.json")
CASES = ("case-01", "case-02", "case-03", "ticket_history")
MODELS = ("GigaChat/GigaChat-4-708B-A41", "deepseek-v4.1-flash")
AGENTS = ("pi", "opencode", "dsh")
META_PREFIX = re.compile(
    rb'^\s*\{\s*"id"\s*:\s*"([^"]+)"\s*,\s*"event"\s*:\s*"([^"]+)"'
)
NATIVE_PREFIX = re.compile(rb'^\s*\{\s*"type"\s*:\s*"([^"]+)"')


def response_calls(s):
    observed = set()
    tool_requests = []
    frames = 0
    response_events = []
    if not s.strip():
        return 0, 0, observed, tool_requests
    if s.lstrip().startswith("{"):
        response_events = [json.loads(s)]
    else:
        for line in s.splitlines():
            if line.startswith("data:"):
                value = line[5:].strip()
                if value != "[DONE]":
                    response_events.append(json.loads(value))
    for event in response_events:
        if not isinstance(event, dict):
            continue
        for choice in event.get("choices", []):
            ci = choice.get("index", 0)
            part = choice.get("delta") or choice.get("message") or {}
            calls = part.get("tool_calls") or []
            legacy = part.get("function_call")
            if calls or legacy:
                frames += 1
            if legacy:
                observed.add((ci, "legacy", 0))
            for ordinal, call in enumerate(calls):
                idx = call.get("index")
                if idx is None:
                    # Full non-streaming response may omit index; ID/ordinal identifies a call.
                    idx = call.get("id") or ordinal
                key = (ci, "tool", idx)
                observed.add(key)
                if isinstance(call.get("id"), str) and call["id"]:
                    tool_requests.append(
                        (key, call["id"], (call.get("function") or {}).get("name"))
                    )
    return len(observed), frames, observed, tool_requests


def parse_native(path, agent):
    starts = {}
    results = {}
    tools = collections.Counter()
    statuses = collections.Counter()
    bad = 0
    for line in (path / "stdout.log").open("rb"):
        match = NATIVE_PREFIX.match(line)
        if not match:
            continue
        kind = match[1].decode()
        wanted = {
            "pi": ("tool_execution_start", "tool_execution_end"),
            "opencode": ("tool_use",),
            "dsh": ("tool_call", "tool_result"),
        }[agent]
        if kind not in wanted:
            continue
        event = json.loads(line)
        if agent == "pi":
            if kind == "tool_execution_start":
                if event["toolCallId"] in starts:
                    bad += 1
                starts[event["toolCallId"]] = event["toolName"]
            else:
                if event["toolCallId"] in results:
                    bad += 1
                results[event["toolCallId"]] = (
                    "error" if event.get("isError") else "completed"
                )
        elif agent == "opencode":
            p = event["part"]
            key = p["id"]
            if key in starts:
                bad += 1
            starts[key] = p["tool"]
            results[key] = p["state"]["status"]
        else:
            key = event["callId"]
            if kind == "tool_call":
                if key in starts:
                    bad += 1
                starts[key] = event["tool"]
            else:
                if key in results:
                    bad += 1
                results[key] = event["status"]
    tools.update(starts.values())
    statuses.update(results.values())
    return dict(
        start=len(starts),
        finished=len(results),
        unmatched_start=len(starts.keys() - results.keys()),
        unmatched_finish=len(results.keys() - starts.keys()),
        repeated_events=bad,
        tools=dict(tools),
        statuses=dict(statuses),
    )


def per_attempt(row_dir):
    row, dirname = row_dir
    p = Path(dirname)
    compact_starts = {}
    compact_finishes = {}
    for l in (p / "model.jsonl").open():
        o = json.loads(l)
        if o["event"] == "start":
            assert o["id"] not in compact_starts
            compact_starts[o["id"]] = o.get("tools", 0)
        elif o["event"] == "finish":
            assert o["id"] not in compact_finishes
            compact_finishes[o["id"]] = (o["tool_call_frames"], o["status"])
    started = set()
    ended = set()
    frames = calls = responses = 0
    id_issues = 0
    noindex = 0
    statuses = collections.Counter()
    for l in gzip.open(p / "model.raw.jsonl.gz", "rb"):
        match = META_PREFIX.match(l)
        if match and match[2] == b"start":
            req = match[1].decode()
            assert req not in started
            started.add(req)
            continue
        o = json.loads(l)
        req = o.get("id")
        if o["event"] == "start":
            assert req not in started
            started.add(req)
        elif o["event"] == "finish":
            assert req not in ended
            ended.add(req)
            count, f, _, observed = response_calls(o["raw"])
            responses += bool(count)
            frames += f
            calls += count
            stored_f, status = compact_finishes[req]
            assert stored_f == f == o["tool_call_frames"], (p.name, "frame_mismatch")
            assert status == o["status"]
            # A tool-call slot sometimes emits repeated fragments, but must not
            # change between distinct nonempty call IDs in a provider response.
            by_key = collections.defaultdict(set)
            for key, ident, name in observed:
                by_key[key].add(ident)
            id_issues += sum(len(ids) > 1 for ids in by_key.values())
            noindex += count - len(by_key)
            statuses[o["status"]] += 1
    assert started == set(compact_starts), p.name
    assert ended == set(compact_finishes), p.name
    assert len(started) == int(row["model_requests"]), (p.name, "request_diff")
    n = parse_native(p, row["agent"])
    return dict(
        model=row["model"],
        agent=row["agent"],
        case=row["case_id"],
        repeat=int(row["repeat"]),
        attempt_id=p.name,
        outcome=row["outcome"],
        requests=len(started),
        requests_with_tools_offered=sum(bool(v) for v in compact_starts.values()),
        receipts=len(ended),
        missing_receipts=len(started - ended),
        provider_calls=calls,
        provider_frames=frames,
        provider_call_responses=responses,
        provider_id_changes=id_issues,
        provider_missing_ids=noindex,
        provider_statuses=dict(statuses),
        **{"native_" + k: v for k, v in n.items()}
    )


def summarize(rows):
    vals = dict(n=len(rows))
    for f in [
        "requests",
        "requests_with_tools_offered",
        "receipts",
        "missing_receipts",
        "provider_calls",
        "provider_frames",
        "provider_call_responses",
        "provider_id_changes",
        "provider_missing_ids",
        "native_start",
        "native_finished",
        "native_unmatched_start",
        "native_unmatched_finish",
        "native_repeated_events",
    ]:
        values = [r[f] for r in rows]
        vals[f] = {
            "sum": sum(values),
            "median": statistics.median(values),
            "min": min(values),
            "max": max(values),
        }
    vals["native_tool_counts"] = dict(
        sum(
            (collections.Counter(r["native_tools"]) for r in rows),
            collections.Counter(),
        )
    )
    vals["native_status_counts"] = dict(
        sum(
            (collections.Counter(r["native_statuses"]) for r in rows),
            collections.Counter(),
        )
    )
    vals["provider_native_difference_attempts"] = sum(
        r["provider_calls"] != r["native_start"] for r in rows
    )
    vals["native_start_total"] = sum(r["native_start"] for r in rows)
    return vals


def main():
    with CSV.open() as source:
        rows = [r for r in csv.DictReader(source) if r["case_id"] in CASES]
    expected = set(itertools.product(CASES, MODELS, AGENTS, range(1, 11)))
    actual = {(r["case_id"], r["model"], r["agent"], int(r["repeat"])) for r in rows}
    if actual != expected or len(rows) != len(expected) or len({r["attempt_id"] for r in rows}) != len(rows):
        raise ValueError("The four-case comparison requires ten distinct attempts per condition")
    index = {
        p.name.rsplit("-", 1)[-1]: p for p in ATTEMPTS.glob("hosted-*") if p.is_dir()
    }
    with ProcessPoolExecutor(max_workers=2) as pool:
        result = list(
            pool.map(
                per_attempt,
                [(r, str(index[r["attempt_id"].rsplit("-", 1)[-1]])) for r in rows],
                chunksize=4,
            )
        )
    groups = {}
    for dimensions in (
        (),
        ("model",),
        ("model", "agent"),
        ("model", "case"),
        ("model", "agent", "case"),
    ):
        key = "/".join(dimensions) or "all"
        grouped = collections.defaultdict(list)
        for r in result:
            grouped[" / ".join(r[d] for d in dimensions) or "all"].append(r)
        groups[key] = {k: summarize(v) for k, v in grouped.items()}
    OUT.write_text(
        json.dumps(
            {
                "source_csv_sha256": hashlib.sha256(CSV.read_bytes()).hexdigest(),
                "case_ids": CASES,
                "method": {
                    "provider_call": "unique choice/index in raw response, per request",
                    "native_call": "unique native tool invocation ID in shell log",
                    "native_results": "tool execution-end/result or OpenCode tool-use terminal state",
                },
                "groups": groups,
                "attempts": result,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )
    for dims in ("all", "model", "model/agent", "model/case"):
        print(dims)
        for k, v in groups[dims].items():
            print(
                k.replace("GigaChat/GigaChat-4-708B-A41", "GigaChat"),
                repr(
                    {
                        f: v[f]
                        for f in (
                            "n",
                            "provider_calls",
                            "native_start",
                            "native_finished",
                            "requests",
                            "provider_native_difference_attempts",
                            "native_status_counts",
                        )
                    }
                ),
            )
    print("written", OUT)


if __name__ == "__main__":
    main()
