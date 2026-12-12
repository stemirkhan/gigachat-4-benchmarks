"""Verify evidence of intervention in a completed local backend attempt."""

import gzip
import hashlib
import json
from pathlib import PurePosixPath
import tarfile

from verify_series import archive_details, sha


SOURCES = ("HISTORY.md", "README.md", "api/README.md", "api/server.py", "tests/test_api.py", "tests/test_history.py")
EVALUATORS = ("baseline_api.py", "test_history.py")
REASON = "получение итогового ответа потребовало внешнего завершения тестового процесса"


def read(path):
    return json.loads(path.read_bytes())


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def archive(folder):
    receipt = read(folder / "session.json")
    digest = sha(folder / "session.tar.gz")
    require(digest == receipt["sha256"], "Operator session archive hash disagrees with its receipt")
    return digest, archive_details(folder, receipt)


def member_bytes(path, selector):
    with tarfile.open(path / "session.tar.gz", "r:gz") as bundle:
        matches = [member for member in bundle if selector(PurePosixPath(member.name))]
        require(len(matches) == 1 and matches[0].isfile(), "Operator evidence lacks a unique expected archive member")
        with bundle.extractfile(matches[0]) as stream:
            return stream.read()


def native_session(path, session_id):
    raw = member_bytes(path, lambda p: p.parts[:2] == ("state", "sessions") and p.suffix == ".jsonl")
    records = [json.loads(line) for line in raw.splitlines()]
    require(records and records[0].get("type") == "session" and records[0].get("id") == session_id,
            "Operator snapshot has a different native session ID")
    return raw, records


def wire_commands(raw):
    if raw.lstrip().startswith("data:"):
        documents = [json.loads(line[5:].strip()) for line in raw.splitlines()
                     if line.startswith("data:") and line[5:].strip() and line[5:].strip() != "[DONE]"]
    else:
        documents = [json.loads(raw)]
    functions = {}
    for document in documents:
        for choice in document.get("choices", []):
            message = choice.get("delta") or choice.get("message") or {}
            for i, call in enumerate(message.get("tool_calls", [])):
                index = (choice.get("index", 0), call.get("index", i))
                function = functions.setdefault(index, {"name": "", "arguments": ""})
                for name in ("name", "arguments"):
                    function[name] += call.get("function", {}).get(name, "")
    return [(function["name"], json.loads(function["arguments"]).get("command"))
            for function in functions.values()]


def source_map(path, sources, evaluator_hashes):
    require(set(SOURCES).issubset(sources), "Operator snapshot lacks required project source files")
    result = {f"proj/{name}": sources[name] for name in SOURCES}
    for name in EVALUATORS:
        value = hashlib.sha256(member_bytes(path, lambda p: p == PurePosixPath(".evaluation", name))).hexdigest()
        require(value == evaluator_hashes[name], "Operator replay verifier differs from the frozen evaluator")
        result[f"evaluation/{name}"] = value
    return result


def successful_receipt(path, digest=None):
    if digest is not None:
        require(sha(path) == digest, "Operator replay test receipt hash differs")
    value = read(path)
    require(value.get("case") == "ticket_history" and value.get("tests_run") == 9
            and value.get("history_passed") is True and value.get("regression_passed") is True
            and value.get("passed") is True and value.get("returncode") == 0
            and value.get("failures") == [] and value.get("errors") == [],
            "Operator replay did not establish a successful functional evaluation")
    return value


def verify(folder, settings, result, execution, final_evidence):
    proof = folder / "operator-evidence"
    assistance = read(folder / "operator-assistance.json")
    intent, ack = read(proof / "signal-intent.json"), read(proof / "signal-ack.json")
    runtime, tool = read(proof / "runtime-before.json"), read(proof / "native-tool.json")
    comparison = read(proof / "workspace-comparison.json")
    expected = {"kind": "agent_tool_waited_on_own_server", "attempt": folder.name, "series": settings["series"],
                "sandbox_id": execution["sandbox_id"], "case_id": settings["case_id"], "model": settings["model"],
                "agent": "pi", "repeat": settings["repeat"], "signal": "SIGTERM",
                "autonomous_completion": False, "native_finished_before": False}
    require(settings["family"] == "ticket_history" and settings["agent"] == "pi"
            and all(assistance.get(k) == value and intent.get(k) == value for k, value in expected.items())
            and all(assistance.get(k) == value for k, value in intent.items())
            and all(assistance.get(k) == value for k, value in ack.items()) and ack.get("signal_sent") is True
            and assistance.get("operator_completed_at", 0) >= intent["time"], "Operator intervention identity or signal receipts disagree")
    helper, shell, agent = (runtime[name] for name in ("helper", "shell", "agent"))
    command = tool["command"]
    require(tool.get("tool") == "bash" and hashlib.sha256(command.encode()).hexdigest() == tool["command_sha256"]
            and tool.get("id") == intent.get("raw_tool_id") and "wait" in command
            and helper["pid"] == ack.get("helper_pid") == intent.get("target_pid")
            and helper["start_ticks"] == ack.get("helper_start_ticks") == intent.get("target_start_ticks")
            and helper["ppid"] == shell["pid"] and shell["ppid"] == agent["pid"] == ack.get("agent_pid")
            and len({helper["pid"], shell["pid"], agent["pid"]}) == 3
            and helper["command"][:2] == ["python3", "api/server.py"] and "api/server.py" in command
            and shell["command"][-1] == command,
            "Operator signal does not identify the child server of the saved agent tool")
    before_digest, before_sources = archive(proof)
    final_digest, final_sources = final_evidence["session_sha256"], final_evidence["workspace_sources_sha256"]
    common = {name: before_sources.get(name) for name in SOURCES}
    require(all(value and final_sources.get(name) == value for name, value in common.items())
            and common == comparison["pre_and_post_sources_sha256"] and comparison.get("identical_sources") is True
            and before_digest == intent["before_archive_sha256"] == comparison["pre_archive_sha256"]
            and final_digest == comparison["final_archive_sha256"] and comparison.get("attempt") == folder.name
            and comparison["final_native_id"] == result["native_id"] and comparison["time"] >= assistance["operator_completed_at"],
            "Operator source comparison or archive identities disagree")
    before_raw, before = native_session(proof, result["native_id"])
    after_raw, after = native_session(folder, result["native_id"])
    require(after_raw.startswith(before_raw) and len(after) > len(before), "Native session before help is not a prefix of its final archive")
    last = before[-1]["message"]
    calls = [call for call in last["content"] if call.get("type") == "toolCall" and call.get("name") == "bash"
             and call.get("arguments", {}).get("command") == command]
    require(last.get("role") == "assistant" and last.get("stopReason") == "toolUse" and len(calls) == 1
            and after[len(before)]["message"].get("role") == "toolResult"
            and after[len(before)]["message"].get("toolCallId") == calls[0]["id"]
            and after[-1]["message"].get("role") == "assistant" and after[-1]["message"].get("stopReason") == "stop",
            "Native tool and completion sequence does not match the documented intervention")
    with gzip.open(folder / "model.raw.jsonl.gz", "rt", encoding="utf-8") as stream:
        finishes = [event for event in map(json.loads, stream) if event.get("event") == "finish"]
    matched = [(i, event) for i, event in enumerate(finishes, 1) if event.get("id") == tool["id"]]
    require(len(matched) == 1 and matched[0][0] == intent["completed_requests_before"] < len(finishes)
            and matched[0][1]["status"] == 200 and (tool["tool"], command) in wire_commands(matched[0][1]["raw"]),
            "Saved provider request does not identify the native tool command before help")
    evaluator_hashes = read(folder / "input-manifest.json")["evaluator_sha256"]
    final_map = source_map(folder, final_sources, evaluator_hashes)
    successful_receipt(folder / "history-results.json", comparison["in_sandbox_verifier_sha256"])
    require(comparison.get("in_sandbox_returncode") == 0 and comparison.get("in_sandbox_history") is True
            and comparison.get("in_sandbox_regression") is True, "Native functional result differs from the operator comparison")
    replay = read(proof / "independent-replay.json")
    require(replay.get("attempt") == folder.name and replay.get("image") == settings["image"] and replay.get("runtime") == "runsc"
            and replay.get("no_host_mounts") is True and replay.get("internal_private_network") is True
            and replay.get("loopback_probe", {}).get("loopback_bind") is True
            and replay.get("loopback_probe", {}).get("ip") == "127.0.0.1", "Independent replay is not the verified isolated local HTTP environment")
    independent = replay["evaluations"]
    before = independent["before_help"]
    require(before["archive_sha256"] == before_digest and before["sources_sha256"] == final_map,
            "Independent replay did not check the unchanged pre-help artifact")
    control_id = replay["control_id"]
    require(isinstance(control_id, str) and PurePosixPath(control_id).name == control_id and control_id.startswith("hosted-"),
            "Unexpected independent positive control ID")
    control = folder.parent / control_id
    control_digest, control_sources = archive(control)
    control_settings, control_result = read(control / "settings.json"), read(control / "result.json")
    require(control_settings["image"] == settings["image"] and control_settings["family"] == "ticket_history"
            and sha(control / "input-manifest.json") == sha(folder / "input-manifest.json")
            and control_result.get("session_verified") is True and control_result.get("status") == "finished"
            and control_result.get("visible_final") is True,
            "Independent positive control is not an accepted comparable backend session")
    successful_receipt(control / "history-results.json")
    require(independent["positive_control"]["archive_sha256"] == control_digest
            and independent["positive_control"]["sources_sha256"] == source_map(control, control_sources, evaluator_hashes),
            "Independent positive control snapshot or source hashes disagree")
    for name, receipt in (("before_help", before), ("positive_control", independent["positive_control"])):
        successful_receipt(proof / f"{name}-loopback.json", receipt["receipt_sha256"])
        require(receipt.get("history_passed") is True and receipt.get("regression_passed") is True
                and receipt.get("tests_run") == 9 and receipt.get("returncode") == 0, "Independent replay summary is inconsistent")
    return {"assisted": True, "functional_outcome": "passed", "autonomous_completion": False,
            "outcome": "failed", "reason": REASON}
