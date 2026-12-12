import json
import tempfile
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import parallel_series as pairs


class CleanAttempts(unittest.TestCase):
    def test_repeated_native_infrastructure_error_parks_only_the_affected_condition(self):
        row = dict(model=pairs.series.MODELS[0], family="bi", case_id="case-01",
                   agent="pi", reasoning=True, repeat=5)
        with tempfile.TemporaryDirectory() as name, patch.object(pairs.series, "append"):
            directory = Path(name) / "practice-ten"
            directory.mkdir()
            future = Future()
            outcome = dict(row, status="finished", interruption="native_error_without_answer",
                           replaces_technical_attempt="old", agent_started=True, visible_final=False,
                           session_verified=True, http_error_responses=0)
            future.set_result((Path(name) / "attempt", outcome))
            self.assertEqual(pairs.record_job(future, row, {}, directory, False), "native_or_transport_failure")

    def test_explicit_dsh_store_error_can_have_exit_zero(self):
        with tempfile.TemporaryDirectory() as name:
            row = dict(agent="dsh", status="finished", returncode=0, visible_final=False, session_verified=True,
                      native_id="session-1", attempt=name)
            error = Path(name) / "stderr.log"
            error.write_text('dsh: session "other": flush on a closed handle\n')
            self.assertIsNone(pairs.rerun_reason(row))
            error.write_text('dsh: session "session-1": flush on a closed handle\n')
            self.assertEqual(pairs.rerun_reason(row), "native session write failed before the final answer")
            self.assertIsNone(pairs.rerun_reason(dict(row, visible_final=True)))

    def test_scoring_does_not_trigger_a_rerun(self):
        for result in ({"table_status": "mismatch"}, {"history_passed": False}, {"build": "failed"},
                       {"evaluation_status": "graded", "resolved": False}):
            self.assertIsNone(pairs.rerun_reason(dict(result, status="finished", session_verified=True)))

    def test_provider_error_in_an_otherwise_finished_session(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name)
            (path / "model.jsonl").write_text(json.dumps({"event": "finish", "finish_reasons": {"0": "null"},
                                                       "content": "", "tool_call_frames": 0}) + "\n")
            self.assertTrue(pairs.rerun_reason(dict(status="finished", session_verified=True, attempt=name)))

    def test_clean_restart_uses_original_inputs_and_new_native_session(self):
        row = dict(model=pairs.series.MODELS[0], family="bi", case_id="case-01", agent="pi",
                   repeat=1, reasoning=True)
        old = dict(row, attempt="old", status="finished", http_error_responses=1)
        progress = {pairs.series.key(row): [old]}
        with tempfile.TemporaryDirectory() as name, ThreadPoolExecutor(1) as pool:
            out = Path(name)
            def worker(settings, parent, mode, env):
                self.assertIsNone(parent)
                self.assertEqual(settings["replaces_technical_attempt"], "old")
                self.assertEqual(pairs.series.key(settings), pairs.series.key(row))
                return out / "second", dict(settings, status="finished", visible_final=True, table_status="mismatch")

            with patch.object(pairs, "worker", worker), patch.object(pairs.series, "append"):
                pairs.submit_pair(pool, {row["model"]: {"STUDIO_SANDBOX_NETWORK": "test"}}, [row],
                                  progress, out, {(row["model"], True): {}}, False)
        entries = progress[pairs.series.key(row)]
        self.assertEqual([entry.get("kind") for entry in entries], [None, "technical_rerun"])
        self.assertEqual(entries[-1]["table_status"], "mismatch")


if __name__ == "__main__":
    unittest.main()
