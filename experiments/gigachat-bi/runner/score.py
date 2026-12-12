"""Collect measured usage and check results delivered by the agent CLI."""

import argparse
import csv
import json
import math
import re
import tarfile
from pathlib import Path, PurePosixPath

EXPECTED = {"actual_october_rub": 100000, "actual_november_rub": 98000,
            "actual_change_pct": -2, "excluded_total_rub": 16000}
EXPECTED_IDS = {"PM-8532", "PM-8557", "PM-8571"}
ANSWER_FIELDS = EXPECTED.keys() | {"excluded_payment_ids", "explanation", "report_verdict",
                                 "report_october_rub", "report_november_rub", "discrepancy_rub", "evidence_ids"}
# Paths in prose, inline code or a Markdown link. Treat an address as one
# token so an external URI or parent traversal cannot match a local suffix.
REFERENCED_JSON = re.compile(
    r"`([^`\n]+?\.json)`|\[[^\]\n]*\]\(([^)\n]+?\.json)\)|"
    r"""(?<![\w/.:\\-])([^\s`'"«»<>()\[\]{},;]+?\.json)(?![\w/:\\-]|\.\w)"""
)
OBJECT_FIELDS = {"checks", "answer", "workspace_checks", "workspace_answer"}


def json_lines(path):
    if path.is_file():
        with path.open(errors="replace") as stream:
            for line in stream:
                # CLI stderr and diagnostics sometimes appear alongside JSONL.
                if line.startswith("{"):
                    try:
                        value = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(value, dict):
                        yield value


def visible_text(message):
    return "".join(part["text"] for part in message.get("content", [])
                   if part.get("type") == "text" and isinstance(part.get("text"), str))


def final_message(attempt, agent):
    # Read the native terminal events. A provider completion can belong to a
    # tool step, session title or subagent, even when it contains valid JSON.
    result, pieces = "", []
    root_session = message_id = None
    goose_tool_call = False
    for event in json_lines(attempt / "stdout.log"):
        kind = event.get("type")
        if agent == "dsh" and kind == "session" and not root_session:
            root_session = event.get("sessionId")
        elif agent == "dsh" and kind == "final" and root_session == event.get("sessionId"):
            result = event.get("text", "") if event.get("reason", {}).get("kind") == "completed" else ""
        elif agent == "hermes" and kind == "result":
            result = event.get("text", "") if event.get("exit_code") == 0 else ""
        elif agent == "pi" and kind == "agent_end":
            messages = event.get("messages") or [{}]
            last = messages[-1]
            result = (visible_text(last) if not event.get("willRetry") and last.get("role") == "assistant"
                      and last.get("stopReason") == "stop" else "")
        elif agent == "pi" and (kind == "agent_start" or kind == "agent_settled" and event.get("aborted")):
            result = ""
        elif agent == "opencode":
            session = event.get("sessionID")
            if not root_session and kind == "step_start":
                root_session = session
            if not session or session != root_session:
                continue
            part = event.get("part", {})
            if kind == "step_start":
                result, pieces, message_id = "", [], part.get("messageID")
            elif kind == "error":
                result = ""
            elif message_id and part.get("messageID") == message_id:
                if kind == "text":
                    pieces.append(part.get("text", ""))
                elif kind == "step_finish" and part.get("reason") == "stop":
                    result = "".join(pieces)
        elif agent == "goose":
            if kind == "message":
                message = event.get("message", {})
                if not message.get("metadata", {}).get("userVisible"):
                    continue
                result = ""
                if message.get("id") != message_id or message.get("role") != "assistant":
                    pieces, goose_tool_call = [], False
                    message_id = message.get("id")
                if message_id and message.get("role") == "assistant" and message["metadata"].get("agentVisible", True):
                    goose_tool_call |= any(p.get("type") == "toolRequest" for p in message.get("content", []))
                    pieces.append(visible_text(message))
            elif kind == "complete" and not goose_tool_call:
                result = "".join(pieces)
    return result if isinstance(result, str) else ""


def candidate(value):
    return isinstance(value, dict) and bool(value.keys() & ANSWER_FIELDS)


def answer_from_text(text):
    # A closing prose paragraph or a later answer can supersede a preceding
    # example. Only accept the trailing JSON result, optionally fenced.
    text = text.rstrip()
    if text.endswith("```"):
        text = text[:-3].rstrip()
    decoder = json.JSONDecoder()
    offset = 0
    while (start := text.find("{", offset)) >= 0:
        try:
            answer, offset = decoder.raw_decode(text, start)
        except ValueError:
            offset = start + 1
            continue
        if offset == len(text) and candidate(answer):
            return answer
    return None


def workspace_answer(attempt, text):
    paths = set()
    for match in REFERENCED_JSON.finditer(text):
        ref = next(part for part in match.groups() if part is not None)
        path = PurePosixPath(ref)
        if "\\" in ref or "://" in ref or ".." in path.parts:
            continue
        if path.is_absolute():
            if not path.is_relative_to("/job"):
                continue
            path = path.relative_to("/job")
        paths.add(path)
    if not paths:
        return None, None, "not_referenced"
    if len(paths) != 1:
        return None, None, "ambiguous_reference"
    path = paths.pop()
    archive = attempt / "session.tar.gz"
    if not archive.is_file():
        return str(path), None, "missing_archive"
    try:
        with tarfile.open(archive, "r:gz") as bundle:
            # Read one regular member in place. Never extract a model-chosen
            # path to the host or follow a tar link. Reject duplicate entries.
            members = [m for m in bundle if PurePosixPath(m.name) == path]
            if not members:
                return str(path), None, "missing_file"
            if len(members) != 1 or not members[0].isfile() or members[0].size > 1024 * 1024:
                return str(path), None, "invalid_member"
            with bundle.extractfile(members[0]) as file:
                answer = json.load(file)
    except (OSError, EOFError, ValueError, tarfile.TarError):
        return str(path), None, "unreadable"
    return (str(path), answer, "read") if candidate(answer) else (str(path), None, "invalid_answer")


def check_fields(answer, expected=None):
    if expected is not None:
        checks = {}
        for key, value in expected.items():
            actual = answer.get(key) if answer else None
            if answer is None or key not in answer:
                checks[key] = False
            elif type(value) in (int, float):
                tolerance = 0.01 if key.endswith("_pct") else 0.005
                checks[key] = type(actual) in (int, float) and math.isfinite(actual) and abs(actual - value) <= tolerance
            elif isinstance(value, list):
                checks[key] = (isinstance(actual, list) and all(isinstance(v, str) for v in actual)
                               and len(actual) == len(value) and set(actual) == set(value))
            else:
                checks[key] = type(actual) is type(value) and actual == value
        return checks
    checks = {key: answer is not None and type(answer.get(key)) in (int, float)
              and answer[key] == value for key, value in EXPECTED.items()}
    ids = answer.get("excluded_payment_ids") if answer else None
    checks["excluded_payment_ids"] = (isinstance(ids, list) and all(isinstance(item, str) for item in ids)
                                      and len(ids) == len(EXPECTED_IDS) and set(ids) == EXPECTED_IDS)
    return checks


def length_finishes(raw):
    """Count choices explicitly stopped for length, including reasoning-only ones."""
    raw = raw.lstrip()
    if raw.startswith("{"):
        frames = [raw]
    else:
        frames = (line[5:].lstrip() for line in raw.splitlines() if line.startswith("data:"))
    capped, reasoning, visible = set(), set(), set()
    for frame in frames:
        if not frame.startswith("{"):
            continue
        try:
            chunk = json.loads(frame)
        except ValueError:
            continue  # The client can disconnect halfway through an SSE frame.
        for choice in chunk.get("choices") or []:
            index = choice.get("index", 0)
            part = choice.get("delta") or choice.get("message") or {}
            if choice.get("finish_reason") == "length":
                capped.add(index)
            thought = part.get("reasoning_content") or part.get("reasoning")
            if isinstance(thought, str) and thought.strip():
                reasoning.add(index)
            content = part.get("content")
            if isinstance(content, list):
                content = visible_text(part)
            if part.get("tool_calls") or part.get("function_call") or (isinstance(content, str) and content.strip()):
                visible.add(index)
    return len(capped), len((capped & reasoning) - visible)


def score(attempt, *, write=True, events=None):
    settings = json.loads((attempt / "settings.json").read_text())
    execution = json.loads((attempt / "execution.json").read_text())
    starts, receipts = {}, {}
    capped_choices, reasoning_only, http_errors = 0, 0, 0
    mock_verified = False
    for event in (json_lines(attempt / "model.jsonl") if events is None else events):
        if event.get("event") == "start":
            starts[event["id"]] = event.get("tools", 0)
        elif event.get("event") == "finish":
            receipts[event["id"]] = event.get("usage")
            mock_verified |= event.get("stage") == "verified_mcp"
            http_errors += (event.get("status") or 0) >= 400
            capped, only_reasoning = length_finishes(event.get("raw") or "")
            capped_choices += capped
            reasoning_only += only_reasoning
    usage = [value for value in receipts.values() if isinstance(value, dict)]
    text = final_message(attempt, settings["agent"])
    answer = answer_from_text(text)
    path, file_answer, file_status = workspace_answer(attempt, text)
    checks = check_fields(answer, settings.get("expected"))
    file_checks = check_fields(file_answer, settings.get("expected"))
    sources = [name for name, obj in (("inline", answer), ("workspace_file", file_answer)) if obj is not None]
    explanations = [obj.get("explanation") for obj in (answer, file_answer) if obj]
    cached = [(value.get("prompt_tokens_details") or {}).get("cached_tokens") for value in usage]
    row = {
        "mode": settings["mode"], "model": settings["model"], "agent": settings["agent"],
        "case_id": settings.get("case_id"), "repeat": settings.get("repeat"),
        "reasoning": settings.get("reasoning"),
        "status": execution["status"], "duration_s": execution["duration_s"],
        "model_requests": len(starts), "auxiliary_requests": sum(not count for count in starts.values()),
        "length_finishes": capped_choices, "reasoning_only_length_finishes": reasoning_only,
        "http_error_responses": http_errors,
        "input_tokens_recorded": sum(value.get("prompt_tokens", 0) for value in usage) if usage else None,
        "output_tokens_recorded": sum(value.get("completion_tokens", 0) for value in usage) if usage else None,
        "cached_input_tokens_recorded": sum(item for item in cached if item is not None)
        if any(item is not None for item in cached) else None,
        "requests_with_usage": len(usage),
        "usage_complete": bool(starts) and starts.keys() == receipts.keys() and len(usage) == len(starts)
        and all("prompt_tokens" in value and "completion_tokens" in value for value in usage),
        "structured_pass": all(checks.values()), "workspace_structured_pass": all(file_checks.values()),
        "delivery_mode": "+".join(sources) if sources else ("text_only" if text else "none"), "workspace_path": path,
        "workspace_status": file_status, "explanation_review": "pending"
        if (any(isinstance(s, str) and s.strip() for s in explanations) or (text and not sources)) else "missing",
        "mock_mcp_verified": mock_verified,
        "checks": checks, "answer": answer, "workspace_checks": file_checks, "workspace_answer": file_answer,
    }
    if write:
        (attempt / "score.json").write_text(json.dumps(row, ensure_ascii=False, indent=2) + "\n")
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("attempt", type=Path, nargs="+")
    parser.add_argument("--csv", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--read-only", dest="write", action="store_false", help="Preserve original attempts (default)")
    mode.add_argument("--write-scores", dest="write", action="store_true", help="Replace score.json in each attempt")
    parser.set_defaults(write=False)
    args = parser.parse_args()
    if not args.write and args.csv and any(args.csv.resolve().is_relative_to(p.resolve()) for p in args.attempt):
        parser.error("Read-only mode requires a CSV path outside the input attempts")
    rows = [score(attempt, write=args.write) for attempt in args.attempt]
    if args.csv:
        fields = [key for key in rows[0] if key not in OBJECT_FIELDS]
        with args.csv.open("w", newline="") as output:
            writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
    else:
        print(json.dumps(rows, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
