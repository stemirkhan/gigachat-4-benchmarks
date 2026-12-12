import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import attempt


class CompletionPolling(unittest.TestCase):
    def test_transient_control_error_does_not_interrupt_agent(self):
        error = subprocess.CalledProcessError(1, ["sandbox", "exec"], stderr="temporary execd failure")
        with tempfile.TemporaryDirectory() as root, patch.object(attempt, "exec_box", side_effect=[error, "running"]) as probe, \
                patch.object(attempt.time, "sleep") as sleep:
            result = attempt.poll_agent_status("existing", Path(root))
            lines = (Path(root) / "status-poll-errors.jsonl").read_text().splitlines()
            self.assertEqual(result, "running")
            self.assertEqual(probe.call_count, 2)
            self.assertEqual(probe.call_args_list[0], probe.call_args_list[1])
            sleep.assert_called_once_with(1)
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])["error"], "CalledProcessError")

    def test_confirmed_exited_sandbox_retains_primary_error(self):
        transient = subprocess.CalledProcessError(1, ["sandbox", "exec"], stderr="initial polling failure")
        stopped = subprocess.CalledProcessError(1, ["sandbox", "exec"], stderr="SANDBOX_NOT_RUNNING")
        with tempfile.TemporaryDirectory() as root, patch.object(attempt, "exec_box", side_effect=[transient, stopped]) as probe, \
                patch.object(attempt.time, "sleep"):
            with self.assertRaises(subprocess.CalledProcessError) as raised:
                attempt.poll_agent_status("existing", Path(root))
            self.assertIs(raised.exception, transient)
            self.assertEqual(probe.call_count, 2)
            rows = [json.loads(line) for line in (Path(root) / "status-poll-errors.jsonl").read_text().splitlines()]
            self.assertEqual([row["sandbox_not_running"] for row in rows], [False, True])
            self.assertEqual(attempt.add_error(raised.exception.stderr, "Export failed"), "initial polling failure; Export failed")


if __name__ == "__main__":
    unittest.main()
