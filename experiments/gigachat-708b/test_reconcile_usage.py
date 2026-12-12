import json
from pathlib import Path
import tempfile
import unittest

from reconcile_usage import reconciliation, USAGE_FIELDS, score


class LateReceipts(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "settings.json").write_text(json.dumps({"agent": "dsh", "model": "lab", "mode": "live"}))
        (self.root / "execution.json").write_text(json.dumps({"status": "finished", "duration_s": 1}))
        events = [{"id": "request", "event": "start", "time": 110, "tools": 1}]
        measured = score(self.root, write=False, events=events)
        self.original = {field: measured[field] for field in USAGE_FIELDS}
        (self.root / "result.json").write_text(json.dumps(self.original))
        events.append({"id": "request", "event": "finish", "elapsed_s": 20, "status": 502})
        (self.root / "model.jsonl").write_text("".join(json.dumps(item) + "\n" for item in events))

    def test_only_completed_after_snapshot(self):
        restored = reconciliation(self.root, 120)
        self.assertEqual(restored["original_usage"], self.original)
        self.assertEqual(restored["final_usage"]["http_error_responses"], 1)
        self.assertEqual(restored["late_events"], [{"id": "request", "event": "finish", "unix": 130, "status": 502}])
        self.assertEqual(json.loads((self.root / "result.json").read_text()), self.original)

    def test_cannot_explain_earlier_errors_as_late(self):
        with self.assertRaisesRegex(ValueError, "No late"):
            reconciliation(self.root, 150)
        (self.root / "result.json").write_text(json.dumps({**self.original, "model_requests": 3}))
        with self.assertRaisesRegex(ValueError, "cannot be reconstructed"):
            reconciliation(self.root, 120)
