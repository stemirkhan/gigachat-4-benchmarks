import csv
import gzip
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import practice_report as report
from hosted_gateway import summarize


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data) + "\n")


class PracticeReportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.run = Path(temporary.name) / "practice-ten"
        self.attempts = Path(temporary.name) / "attempts"
        self.run.mkdir()
        self.attempts.mkdir()

    def test_frozen_counts(self):
        original, new = report.universe(True), report.universe()
        self.assertEqual(len(original), 64)
        self.assertEqual(len(new), 272)
        self.assertEqual(len({*original, *new}), 336)
        self.assertEqual(sum(key[1] != "swe" for key in new), 240)
        self.assertEqual({key[-1] for key in new if key[1] == "swe"}, set(range(2, 10)))

    def test_technical_restart_is_not_a_second_measured_solution(self):
        key = report.universe()[0]
        prior = dict(attempt="/work/old", outcome="technical", duration_s=4, model_requests=2,
                     input_tokens_total=20, output_tokens_recorded=10, usage_complete=True)
        final = dict(attempt="/work/new", outcome="passed", duration_s=8, model_requests=3,
                     input_tokens_total=40, output_tokens_recorded=12, usage_complete=True, input_counters_available=True)
        row = report.summarize_cell(key, [prior, final])
        self.assertEqual((row["outcome"], row["duration_s"], row["technical_duration_s"]), ("passed", 8, 4))
        self.assertEqual((row["input_tokens_total"], row["technical_input_tokens_total"]), (40, 20))
        self.assertEqual(report.summarize_cell(key, [final, {**final, "attempt": "/work/duplicate"}])["outcome"], "integrity_error")
        self.assertEqual(report.summarize_cell(key, [prior], "awaiting_ledger")["outcome"], "awaiting_ledger")

    def test_incomplete_metrics_do_not_enter_median_or_score(self):
        identity = report.universe()[0]
        first = {**dict(zip(report.hosted.IDENTITY, identity)), "outcome": "passed", "duration_s": 5,
                 "input_tokens_total": 100, "input_counters_available": True, "output_tokens_recorded": 12,
                 "usage_complete": True}
        pending = {**first, "repeat": identity[-1] + 1, "outcome": "review_pending", "duration_s": 100}
        incomplete = {**first, "repeat": identity[-1] + 2, "input_tokens_total": 999,
                      "input_counters_available": False, "usage_complete": False, "duration_s": 6}
        data = report.panel([first, pending, incomplete])["models"][identity[0]]
        self.assertEqual(data["evaluated"], 2)
        self.assertEqual(data["duration_s"], {"median": 5.5, "included": 2})
        self.assertEqual(data["input_tokens_total"], {"median": 100, "included": 1})

    def test_gate_requires_all_practice_reviews_but_not_new_swe_assessments(self):
        original = {key: {**dict(zip(report.hosted.IDENTITY, key)), "outcome": "passed", "cohort": "historical"}
                    for key in report.universe(True)}
        inputs = {(family, case): {"task": case} for family, case in (*report.PRACTICE_CASES, *(("swe", c) for c in report.SWE_CASES))}
        provenance = {"baseline_csv_sha256": "csv-hash", "baseline_audit_sha256": "audit-hash"}
        save(self.run / "baseline.json", {"csv_sha256": "csv-hash", "audit_sha256": "audit-hash", "practice": 60,
             "swe": 4, "same_inputs_as_baseline": True, "input_sha256": {case: hashlib.sha256(case.encode()).hexdigest()
             for _, case in inputs}})
        plan = [dict(zip(report.hosted.IDENTITY, key)) for key in report.universe()]
        save(self.run / "plan.json", plan)
        rows = [{**row, "attempt": str(self.attempts / f"hosted-{i}")} for i, row in enumerate(plan) if row["family"] != "swe"]
        ledger = self.run / "episodes.jsonl"
        ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
        def verified(row, *_args):
            return {**row, "outcome": "passed", "archive_verified": True, "review_verified": True}
        with patch.object(report, "baseline_rows", return_value=(original, inputs, {}, provenance.copy())), \
                patch.object(report, "verify_episode", side_effect=verified):
            self.assertTrue(report.practice_ready(self.run, attempts=self.attempts))
            result = report.write_report(self.run, attempts=self.attempts)
            self.assertEqual((result["practice"]["evaluated"], result["swe"]["evaluated"]), (300, 4))
            with (self.run / "report/measurements.csv").open(newline="") as source:
                self.assertEqual(len(list(csv.DictReader(source))), 336)
            ledger.write_text("".join(json.dumps(row) + "\n" for row in rows[:-1]))
            self.assertFalse(report.practice_ready(self.run, attempts=self.attempts))

    def ticket(self, repeat=3):
        folder = self.attempts / "hosted-opencode-ticket-history-123456789abc"
        folder.mkdir()
        key = (report.MODELS[0], "ticket_history", "ticket_history", "opencode", True, repeat)
        prompt = "Build a local ticket history view."
        profile = {"chat_template_kwargs": {"reasoning": True}}
        settings = {**dict(zip(report.hosted.IDENTITY, key)), "series": self.run.name, "mode": "live",
                    "task": prompt, "prompt_this_episode": prompt, "provider_parameters": profile,
                    "image": "fixture-image", "parent": None, "native_id": None}
        save(folder / "settings.json", settings)
        save(folder / "input-manifest.json", {"template_sha256": "local-fixture"})
        execution = {"status": "finished", "duration_s": 3, "returncode": 0, "sandbox_retained": False,
                     "elapsed_with_setup_s": 6}
        save(folder / "execution.json", execution)
        session = "ses-fixture"
        logs = [{"type": "step_start", "sessionID": session, "part": {"messageID": "message"}},
                {"type": "text", "sessionID": session, "part": {"messageID": "message", "text": "Done"}},
                {"type": "step_finish", "sessionID": session, "part": {"messageID": "message", "reason": "stop"}}]
        (folder / "stdout.log").write_text("".join(json.dumps(line) + "\n" for line in logs))
        (folder / "final-message.txt").write_text(report.final_message(folder, "opencode"))
        checks = {"tests_run": 9, "failures": 0, "errors": 0, "history_passed": True, "regression_passed": True}
        save(folder / "history-results.json", {**checks, "returncode": 0})
        members = {"./state/xdg_data_home/opencode/opencode.db": b"fixture native history",
                   "./api/server.py": b"# local ticket fixture\n", "./history-results.json": json.dumps(checks).encode()}
        with tarfile.open(folder / "session.tar.gz", "w:gz") as archive:
            for name, payload in members.items():
                item = tarfile.TarInfo(name)
                item.size = len(payload)
                archive.addfile(item, io.BytesIO(payload))
        save(folder / "session.json", {"sha256": report.verifier.sha(folder / "session.tar.gz"), "files": list(members),
                                        "bytes": (folder / "session.tar.gz").stat().st_size})
        tool = {"type": "function", "function": {"name": "read"}}
        start = {"event": "start", "id": "req", "tools": 1, "request": {"messages": [{"role": "user", "content": prompt}], "tools": [tool]}}
        response = json.dumps({"model": key[0], "choices": [{"index": 0, "message": {"content": "Done"}, "finish_reason": "stop"}],
                               "usage": {"prompt_tokens": 17, "completion_tokens": 4, "prompt_tokens_details": {"cached_tokens": 3}}})
        finish = {"event": "finish", "id": "req", "status": 200, **summarize(response.encode(), False)}
        (folder / "model.jsonl").write_text(json.dumps(start) + "\n" + json.dumps(finish) + "\n")
        with gzip.open(folder / "model.raw.jsonl.gz", "wt") as raw:
            raw.write(json.dumps(start) + "\n" + json.dumps({**finish, "raw": response}) + "\n")
        usage = report.score(folder, write=False)
        result = {**settings, **execution, "native_id": session, "visible_final": True, "agent_started": True,
                  "attempt": str(folder), "kind": "original", "session_verified": True, "history_passed": True,
                  "regression_passed": True, **{field: usage[field] for field in report.USAGE_FIELDS}}
        save(folder / "result.json", result)
        return folder, {**result, "kind": "fresh"}, {("ticket_history", "ticket_history"): {
            "manifest_sha256": report.verifier.sha(folder / "input-manifest.json"), "task": prompt, "image": "fixture-image"}}, {key[0]: profile}

    def test_actual_receipt_verification_and_tampered_archive(self):
        folder, row, inputs, profiles = self.ticket()
        result = report.verify_episode(row, self.run, inputs, profiles, [], [], self.attempts)
        self.assertEqual(result["outcome"], "passed")
        self.assertEqual(result["input_tokens_total"], 20)
        self.assertTrue(result["archive_verified"])
        self.assertTrue(result["review_verified"])
        with (folder / "session.tar.gz").open("ab") as stream:
            stream.write(b"tampered")
        with self.assertRaisesRegex(ValueError, "archive checksum"):
            report.verify_episode(row, self.run, inputs, profiles, [], [], self.attempts)

    def test_extra_practice_accepts_only_matching_high_repeat_series(self):
        from practice_assessment import identity
        self.run = self.run.with_name("practice-extra-r11")
        self.run.mkdir()
        folder, row, inputs, profiles = self.ticket(repeat=11)
        result = report.verify_episode(row, self.run, inputs, profiles, [], [], self.attempts)
        self.assertEqual(result["outcome"], "passed")
        settings = report.read(folder / "settings.json")
        native = report.read(folder / "result.json")
        for series, repeat in (("practice-ten", 11), ("practice-extra-r12", 11), ("practice-extra-r011", 11),
                               ("practice-extra-r11", 10), ("swe-extra-r11", 11)):
            save(folder / "settings.json", {**settings, "series": series, "repeat": repeat})
            save(folder / "result.json", {**native, "series": series, "repeat": repeat})
            with self.assertRaises(ValueError):
                identity(folder)
        save(folder / "settings.json", settings)
        save(folder / "result.json", {**native, "series": "practice-extra-r12"})
        with self.assertRaisesRegex(ValueError, "differs"):
            identity(folder)

    def test_scheduled_handoff_is_not_a_model_attempt_and_allows_first_fresh_start(self):
        final_folder, final, inputs, profiles = self.ticket()
        reserve = self.attempts / "hosted-opencode-ticket-history-abcdefabcdef"
        reserve.mkdir()
        settings = report.read(final_folder / "settings.json")
        save(reserve / "settings.json", settings)
        (reserve / "input-manifest.json").write_bytes((final_folder / "input-manifest.json").read_bytes())
        save(self.run / "scale-to-four.json", {"action": "drain dispatch only while the existing native sessions finish"})
        error = "RuntimeError: " + report.HANDOFF_MESSAGE
        execution = {"status": "environment_error", "duration_s": None, "returncode": None, "sandbox_id": None,
                     "sandbox_retained": False, "error": error, "elapsed_with_setup_s": .4}
        save(reserve / "execution.json", execution)
        (reserve / "final-message.txt").write_text("")
        measured = report.score(reserve, write=False)
        prior = {**settings, **execution, "attempt": str(reserve), "kind": "original", "visible_final": False,
                 "session_verified": False, "agent_started": False, **{k: measured[k] for k in report.USAGE_FIELDS}}
        save(reserve / "result.json", prior)
        reserved = report.verify_episode({**prior, "kind": "fresh"}, self.run, inputs, profiles, [], [], self.attempts)
        self.assertEqual(reserved["outcome"], "prestart_handoff")
        self.assertEqual(reserved["input_tokens_total"], 0)
        cell = report.summarize_cell(report.hosted.key(final), [reserved])
        self.assertEqual((cell["outcome"], cell["prestart_handoffs"], cell["technical_episodes"]), ("not_run", 1, 0))
        self.assertIsNone(cell.get("attempt_id"))
        verified = report.verify_episode(final, self.run, inputs, profiles, [reserved], [], self.attempts)
        cell = report.summarize_cell(report.hosted.key(final), [reserved, verified])
        self.assertEqual((cell["outcome"], cell["prestart_handoffs"], cell["technical_episodes"]), ("passed", 1, 0))

        technical = {"attempt": "previous-technical", "outcome": "technical", "agent_started": True}
        replacement = {"replaces_technical_attempt": technical["attempt"]}
        save(reserve / "settings.json", {**settings, **replacement})
        save(reserve / "result.json", {**prior, **replacement})
        reserved_retry = report.verify_episode({**prior, **replacement, "kind": "technical_rerun"},
                                               self.run, inputs, profiles, [technical], [], self.attempts)
        self.assertEqual(reserved_retry["outcome"], "prestart_handoff")
        retry = {"replaces_technical_attempt": reserved_retry["attempt"]}
        save(final_folder / "settings.json", {**settings, **retry})
        save(final_folder / "result.json", {**report.read(final_folder / "result.json"), **retry})
        verified_retry = report.verify_episode({**final, **retry, "kind": "technical_rerun"},
                                               self.run, inputs, profiles, [technical, reserved_retry], [], self.attempts)
        cell = report.summarize_cell(report.hosted.key(final), [technical, reserved_retry, verified_retry])
        self.assertEqual((cell["outcome"], cell["prestart_handoffs"], cell["technical_episodes"]), ("passed", 1, 1))

        save(reserve / "settings.json", settings)
        save(reserve / "result.json", prior)
        (reserve / "agent-start.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "Handoff marker disagrees"):
            report.verify_episode({**prior, "kind": "fresh"}, self.run, inputs, profiles, [], [], self.attempts)


if __name__ == "__main__":
    unittest.main()
