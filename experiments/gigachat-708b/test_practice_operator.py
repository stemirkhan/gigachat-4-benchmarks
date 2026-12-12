import gzip
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest

import practice_operator as operator
import practice_report as report


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value) + "\n")


def digest(value):
    return hashlib.sha256(value).hexdigest()


def jsonl(values):
    return "".join(json.dumps(value) + "\n" for value in values).encode()


class OperatorTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.attempt = root / "hosted-pi-ticket-history-fixture"
        self.proof = self.attempt / "operator-evidence"
        self.control = root / "hosted-pi-ticket-history-control"
        self.settings = dict(family="ticket_history", case_id="ticket_history", agent="pi", repeat=9,
                             model=report.MODELS[0], series="practice-ten", image="pinned-fixture")
        self.result = dict(native_id="native-session", status="finished", session_verified=True, visible_final=True)
        self.execution = dict(sandbox_id="isolated-fixture")
        self.sources = {name: name.encode() + b" fixture" for name in operator.SOURCES}
        self.evaluators = {name: name.encode() + b" frozen verifier" for name in operator.EVALUATORS}
        self.code = "python3 api/server.py & wait"
        self.history = {"case": "ticket_history", "tests_run": 9, "failures": [], "errors": [], "passed": True,
                        "history_passed": True, "regression_passed": True, "returncode": 0}
        self.start = [{"type": "session", "id": "native-session"}, {"message": {"role": "assistant", "stopReason": "toolUse",
            "content": [{"type": "toolCall", "name": "bash", "id": "pi-tool", "arguments": {"command": self.code}}]}}]
        self.end = self.start + [{"message": {"role": "toolResult", "toolCallId": "pi-tool"}},
                                 {"message": {"role": "assistant", "stopReason": "stop"}}]
        self.before_digest = self.save_archive(self.proof, self.sources, self.start, False)
        self.final_digest = self.save_archive(self.attempt, self.sources, self.end, True)
        self.control_digest = self.save_archive(self.control, self.sources, self.end, True)
        manifest = {"evaluator_sha256": {name: digest(data) for name, data in self.evaluators.items()}}
        for folder in (self.attempt, self.control):
            write(folder / "settings.json", self.settings)
            write(folder / "result.json", self.result)
            write(folder / "input-manifest.json", manifest)
            write(folder / "history-results.json", self.history)
        source_sha = {name: digest(data) for name, data in self.sources.items()}
        intent = {"kind": "agent_tool_waited_on_own_server", "attempt": self.attempt.name, "series": "practice-ten",
                  "sandbox_id": self.execution["sandbox_id"], "case_id": "ticket_history", "model": self.settings["model"],
                  "agent": "pi", "repeat": 9, "signal": "SIGTERM", "time": 1, "operator_completed_at": 2,
                  "autonomous_completion": False, "native_finished_before": False, "target_pid": 8, "target_start_ticks": "15",
                  "before_archive_sha256": self.before_digest, "raw_tool_id": "wire-request", "completed_requests_before": 1}
        intent.pop("operator_completed_at")
        ack = {"signal_sent": True, "helper_pid": 8, "helper_start_ticks": "15", "agent_pid": 6}
        write(self.attempt / "operator-assistance.json", {**intent, **ack, "operator_completed_at": 2})
        write(self.proof / "signal-intent.json", intent)
        write(self.proof / "signal-ack.json", ack)
        write(self.proof / "native-tool.json", {"tool": "bash", "command": self.code, "command_sha256": digest(self.code.encode()), "id": "wire-request"})
        write(self.proof / "runtime-before.json", {"helper": {"pid": 8, "ppid": 7, "start_ticks": "15", "command": ["python3", "api/server.py"]},
              "shell": {"pid": 7, "ppid": 6, "command": ["bash", "-c", self.code]}, "agent": {"pid": 6}})
        write(self.proof / "workspace-comparison.json", {"attempt": self.attempt.name, "time": 3, "pre_archive_sha256": self.before_digest,
              "final_archive_sha256": self.final_digest, "identical_sources": True, "pre_and_post_sources_sha256": source_sha,
              "final_native_id": "native-session", "in_sandbox_returncode": 0, "in_sandbox_history": True, "in_sandbox_regression": True,
              "in_sandbox_verifier_sha256": operator.sha(self.attempt / "history-results.json")})
        raw = json.dumps({"choices": [{"message": {"tool_calls": [{"function": {"name": "bash", "arguments": json.dumps({"command": self.code})}}]}}]})
        with gzip.open(self.attempt / "model.raw.jsonl.gz", "wb") as stream:
            stream.write(jsonl([{"event": "finish", "id": "wire-request", "status": 200, "raw": raw}, {"event": "finish", "id": "after-help"}]))
        source_map = {f"proj/{name}": value for name, value in source_sha.items()}
        source_map.update({f"evaluation/{name}": digest(data) for name, data in self.evaluators.items()})
        evaluations = {}
        for name, sha in (("before_help", self.before_digest), ("positive_control", self.control_digest)):
            receipt_path = self.proof / f"{name}-loopback.json"
            write(receipt_path, self.history)
            evaluations[name] = {"archive_sha256": sha, "sources_sha256": source_map, "receipt_sha256": operator.sha(receipt_path),
                                 **{field: self.history[field] for field in ("history_passed", "regression_passed", "tests_run", "returncode")}}
        write(self.proof / "independent-replay.json", {"attempt": self.attempt.name, "image": self.settings["image"], "runtime": "runsc",
              "no_host_mounts": True, "internal_private_network": True, "loopback_probe": {"loopback_bind": True, "ip": "127.0.0.1"},
              "control_id": self.control.name, "evaluations": evaluations})

    def save_archive(self, folder, sources, session, evaluated):
        folder.mkdir(parents=True, exist_ok=True)
        files = {**sources, "state/sessions/native.jsonl": jsonl(session)}
        if evaluated:
            files.update({f".evaluation/{name}": data for name, data in self.evaluators.items()})
        path = folder / "session.tar.gz"
        with tarfile.open(path, "w:gz") as tar:
            for name, data in files.items():
                member = tarfile.TarInfo("./" + name)
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))
        sha = operator.sha(path)
        write(folder / "session.json", {"sha256": sha, "bytes": path.stat().st_size, "files": ["./" + name for name in files]})
        return sha

    def verify(self):
        sha, paths = operator.archive(self.attempt)
        return operator.verify(self.attempt, self.settings, self.result, self.execution,
                               {"session_sha256": sha, "workspace_sources_sha256": paths})

    def test_functional_pass_is_separate_from_autonomy(self):
        value = self.verify()
        self.assertEqual(value, {"assisted": True, "functional_outcome": "passed", "autonomous_completion": False,
                                 "outcome": "failed", "reason": operator.REASON})

    def test_signal_must_match_child_process(self):
        path = self.proof / "signal-ack.json"
        write(path, {**operator.read(path), "helper_pid": 6})
        with self.assertRaisesRegex(ValueError, "signal"):
            self.verify()

    def test_changed_source_archive_is_rejected(self):
        self.save_archive(self.proof, {**self.sources, "api/server.py": b"changed"}, self.start, False)
        with self.assertRaisesRegex(ValueError, "source comparison"):
            self.verify()

    def test_replay_must_match_saved_receipt(self):
        path = self.proof / "before_help-loopback.json"
        write(path, {**self.history, "returncode": 1})
        with self.assertRaisesRegex(ValueError, "receipt hash"):
            self.verify()

    def test_efficiency_keeps_assisted_session_and_autonomous_coverage(self):
        identity = (report.MODELS[0], "ticket_history", "ticket_history", "pi", True, 9)
        row = {**dict(zip(report.hosted.IDENTITY, identity)), **self.verify(), "duration_s": 100,
               "model_requests": 20, "input_tokens_total": 10000, "output_tokens_recorded": 500,
               "input_counters_available": True, "usage_complete": True}
        other = {**row, "repeat": 10, "assisted": False, "outcome": "passed", "autonomous_completion": True, "duration_s": 20}
        data = report.panel([row, other])["models"][report.MODELS[0]]
        self.assertEqual((data["functional_passed"], data["outcomes"], data["assisted"]), (2, {"failed": 1, "passed": 1}, 1))
        self.assertEqual(data["duration_s"], {"median": 60, "included": 2})
        self.assertEqual(data["autonomous_metrics"]["duration_s"], {"median": 20, "included": 1})


if __name__ == "__main__":
    unittest.main()
