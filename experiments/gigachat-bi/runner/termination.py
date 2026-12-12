"""Identify interruptions from the root CLI session, independently of test results."""

from runner.score import json_lines


def completed_with_final(record):
    saved = record.get("captured", record.get("session_verified"))
    return bool(record.get("status") == "finished" and record.get("visible_final") and saved
                and (record.get("kind") != "resume" or record.get("restored_conversation")))


def interruption(attempt, agent, status):
    if status in {"timeout", "interrupted_after_start", "global_budget_checkpoint"}:
        return status
    root = terminal = None
    for event in json_lines(attempt / "stdout.log"):
        kind = event.get("type")
        if agent == "dsh":
            if kind == "session" and root is None:
                root = event.get("sessionId")
            elif kind == "final" and root and event.get("sessionId") == root:
                terminal = event.get("reason", {}).get("kind")
        elif agent == "pi":
            if kind == "agent_start":
                terminal = None
            elif kind == "agent_end" and not event.get("willRetry"):
                message = (event.get("messages") or [{}])[-1]
                terminal = message.get("stopReason") if message.get("role") == "assistant" else None
        elif agent == "opencode":
            if kind == "step_start" and root is None:
                root = event.get("sessionID")
            if root and event.get("sessionID") == root:
                if kind in {"step_start", "error"}:
                    terminal = None
                elif kind == "step_finish":
                    terminal = event.get("part", {}).get("reason")
    if terminal in {"max-tokens", "length"}:
        return "generation_length"
    if terminal == "error":
        return "native_error_without_answer"
    return None
