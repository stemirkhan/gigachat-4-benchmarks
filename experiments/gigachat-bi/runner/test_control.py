import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from control import digest, run_control


class ControlTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.snapshot = self.root / "input.json"
        self.prompt = "Один и тот же журнал платежей."
        self.snapshot.write_text(json.dumps({"prompt": self.prompt, "prompt_sha256": digest(self.prompt)}))

    def test_dry_models_share_stimulus_and_do_not_overwrite(self):
        with patch("control.TunnelConnection") as transport:
            for model in ("gigachat", "qwen"):
                output = self.root / model
                run_control(self.snapshot, model, output, 5, dry_run=True)
                request = json.loads((output / "request.json").read_text())
                self.assertEqual(request["messages"], [{"role": "user", "content": self.prompt}])
                self.assertNotIn("tools", request)
                self.assertTrue({"max_tokens", "max_completion_tokens", "n_predict"}.isdisjoint(request))
                option = "reasoning" if model == "gigachat" else "enable_thinking"
                self.assertEqual(request["chat_template_kwargs"], {option: False})
                with self.assertRaises(FileExistsError):
                    run_control(self.snapshot, model, output, 5, dry_run=True)
            transport.assert_not_called()

    def test_cutoff_retains_raw_usage_and_cutoff_reason(self):
        output = self.root / "recorded"
        usage = {"prompt_tokens": 34, "completion_tokens": 4096}
        reply = json.dumps({"usage": usage, "choices": [
            {"finish_reason": "length", "message": {"content": "", "reasoning_content": "partial"}}
        ]}).encode()
        inventory = Mock(status=200)
        inventory.read.return_value = b'{"data":[{"id":"gigachat"}]}'
        response = Mock(status=200)
        response.read.return_value = reply
        with patch("control.TunnelConnection") as transport:
            transport.return_value.getresponse.side_effect = [inventory, response]
            result = run_control(self.snapshot, "gigachat", output, 5)
        self.assertEqual((output / "response.raw").read_bytes(), reply)
        self.assertEqual(result["status"], "truncated")
        self.assertEqual(result["usage"], usage)
        self.assertFalse(result["structured_pass"])

    def test_changed_stimulus_fails_before_model_or_output(self):
        snapshot = json.loads(self.snapshot.read_text())
        snapshot["prompt"] += " changed"
        self.snapshot.write_text(json.dumps(snapshot))
        output = self.root / "unused"
        with patch("control.TunnelConnection") as transport, self.assertRaises(ValueError):
            run_control(self.snapshot, "gigachat", output, 5)
        transport.assert_not_called()
        self.assertFalse(output.exists())

    def test_oversized_input_is_recorded_before_generation(self):
        data = json.loads(self.snapshot.read_text())
        data["check_context"] = True
        self.snapshot.write_text(json.dumps(data))
        inventory = Mock(status=200)
        inventory.read.return_value = b'{"data":[{"id":"gigachat"}]}'
        properties = Mock(status=200)
        properties.read.return_value = b'{"default_generation_settings":{"n_ctx":4096}}'
        tokens = Mock(status=200)
        tokens.read.return_value = json.dumps({"tokens": [1] * 4097}).encode()
        with patch("control.TunnelConnection") as transport:
            transport.return_value.getresponse.side_effect = [inventory, properties, tokens]
            result = run_control(self.snapshot, "gigachat", self.root / "oversized", 5)
            routes = [call.args[1] for call in transport.return_value.request.call_args_list]
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["input_tokens_without_template"], 4097)
        self.assertNotIn("/v1/chat/completions", routes)


if __name__ == "__main__":
    unittest.main()
