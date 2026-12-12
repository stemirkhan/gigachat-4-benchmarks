import asyncio
import json
from contextlib import nullcontext, redirect_stdout
from io import StringIO
from pathlib import Path
import tempfile
import subprocess
import unittest
from unittest.mock import AsyncMock, Mock, patch

from calibration import evaluate, expected, sql
from bridge import copy_stream
from gateway import normalize, repeated_instance_lookup
import run


class CalibrationTests(unittest.TestCase):
    def test_only_pre_agent_distribution_failure_can_retry(self):
        failed = subprocess.CalledProcessError(1, ["ctl.py", "create"], stderr="SANDBOX_EXECD_DISTRIBUTION_FAILED")
        success = subprocess.CompletedProcess(["ctl.py", "create"], 0, "sandbox-id")
        with patch.object(run.subprocess, "run", side_effect=[failed, success]) as execute, patch.object(run.time, "sleep"):
            self.assertEqual(run.sandbox("create", "fixture", check=True).stdout, "sandbox-id")
            self.assertEqual(execute.call_count, 2)
        for action, error in (("exec", failed), ("create", subprocess.CalledProcessError(1, [], stderr="other error"))):
            with (patch.object(run.subprocess, "run", side_effect=error) as execute,
                  self.assertRaises(subprocess.CalledProcessError)):
                run.sandbox(action, "fixture", check=True)
            self.assertEqual(execute.call_count, 1)

    def test_roundtrip_requires_both_mcp_result_and_final_receipt(self):
        nonce = "d93b54"
        token = expected(nonce)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            call = {"id": "call-1", "function": {"name": "mcp__superset__call_tool",
                    "arguments": json.dumps({"name": "execute_sql", "arguments": {"request": {"sql": sql(nonce)}}})}}
            response = {"role": "tool", "tool_call_id": "call-1", "content": token}
            messages = [{"role": "assistant", "tool_calls": [call]}, response]
            record = {"event": "start", "request": {"messages": messages}}
            (folder / "stdout.log").write_text(json.dumps({"type": "result", "exit_code": 0, "text": token}))
            (folder / "model.jsonl").write_text(json.dumps(record))
            self.assertFalse(evaluate(folder, "hermes", nonce)["tool_returned_probe"])
            # Even perfectly formed CLI tool history cannot substitute for a relay receipt.
            source = AsyncMock()
            source.read.side_effect = [b'{"probe":"' + token[:6].encode(), token[6:].encode() + b'"}', b'']
            sink = Mock()
            sink.drain = AsyncMock()
            asyncio.run(copy_stream(source, sink, (token.encode(), folder / "mcp-receipt.txt")))
            self.assertTrue(all(evaluate(folder, "hermes", nonce).values()))
            (folder / "stdout.log").write_text("")
            self.assertFalse(evaluate(folder, "hermes", nonce)["cli_returned_probe"])

    def test_loop_guard_resets_on_other_work_and_new_user_turn(self):
        def turn(name, args="{}"):
            return [{"role": "assistant", "tool_calls": [{"function": {"name": name, "arguments": args}}]},
                    {"role": "tool", "content": "received"}]
        lookup = turn("mcp__superset__get_instance_info")
        self.assertTrue(repeated_instance_lookup(lookup * 4))
        self.assertFalse(repeated_instance_lookup(lookup * 3))
        for change in (turn("mcp__superset__execute_sql"), [{"role": "user", "content": "next"}],
                       turn("mcp__superset__get_instance_info", '{"refresh":true}')):
            self.assertFalse(repeated_instance_lookup(lookup * 3 + change + lookup))

    def test_protocol_settings_and_archived_default(self):
        for model, option in (("gigachat", "reasoning"), ("qwen", "enable_thinking")):
            for metadata, value in (({"model": model}, True), ({"model": model, "reasoning": False}, False)):
                body = normalize({"messages": [], "max_tokens": 4096, "n_predict": 32,
                                  "max_completion_tokens": 8192}, metadata)
                self.assertEqual(body["chat_template_kwargs"], {option: value})
                self.assertTrue({"max_tokens", "max_completion_tokens", "n_predict"}.isdisjoint(body))

    def test_failed_calibration_skips_measured_case_and_keeps_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            with (patch.object(run, "WORK", work), patch.object(run, "private_services", nullcontext),
                  patch("sys.argv", ["run.py", "smoke", "--agents", "pi"]),
                  patch.object(run, "run_attempt", return_value=(work / "calibration-1", {"ready": False})) as attempt,
                  redirect_stdout(StringIO())):
                self.assertEqual(run.main(), 1)
            attempt.assert_called_once()
            receipt = json.loads(next(work.glob("*.outcomes.json")).read_text())
            self.assertEqual(receipt["outcomes"][0]["bi_status"], "skipped_calibration")
