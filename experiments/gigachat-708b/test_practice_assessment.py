"""Tests use synthetic archive fixtures, never actual agents or provider calls."""

import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest

from bi.casepack import assess
from bi_memo_review import PACK, CRITERIA, record
from practice_assessment import inspect_attempt, record_table_reading, sha


class AssessmentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.settings = {"model": "synthetic fixture", "agent": "pi", "family": "bi",
                         "case_id": "case-03", "reasoning": True, "repeat": 3, "mode": "live"}
        self.result = dict(self.settings, status="finished", session_verified=True)
        self.write("settings.json", self.settings)
        self.write("result.json", self.result)
        self.memo = "Illustrative fixture; no real model response."
        self.csv = """# First line, descriptive note
Канал,Октябрь 1–20,Ноябрь 1–20,Изменение (руб.)
web,2351775,1896150,-455625
retail,2274275,2062576,-211700
partner,2438275,1668850,-769425
Итого,7064325,5627575,-1436750
"""
        self.archive()

    def write(self, filename, value):
        (self.path / filename).write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    def archive(self):
        self.save_archive({"./sverka.csv": self.csv, "./brief.md": self.memo})
        self.write("bi-assessment.json", assess(PACK, self.settings["case_id"], self.path))

    def save_archive(self, members):
        path = self.path / "session.tar.gz"
        with tarfile.open(path, "w:gz") as bundle:
            for name, value in members.items():
                content = value.encode()
                item = tarfile.TarInfo(name)
                item.size = len(content)
                bundle.addfile(item, io.BytesIO(content))
        self.write("session.json", {"sha256": sha(path), "bytes": path.stat().st_size, "files": list(members)})

    def review(self):
        labels = {name: {"status": "fail", "note": "Fixture contains no answer", "evidence": [self.memo]}
                  for name in CRITERIA}
        return record(self.path, labels)

    def test_pending_until_reviewed(self):
        result = inspect_attempt(self.path)
        self.assertTrue(result["archive_verified"])
        self.assertEqual(result["checks"]["table_status"], "unreadable")
        self.assertIn("BI memo needs independent rubric reading", result["pending"])
        self.review()
        checked = inspect_attempt(self.path)
        self.assertEqual(checked["checks"]["memo_review"], "failed")
        self.assertNotIn("BI memo needs independent rubric reading", checked["pending"])

    def test_explicit_csv_cells_preserve_primary_receipt(self):
        primary = sha(self.path / "bi-assessment.json")
        rows = {"web": 3, "retail": 4, "partner": 5, "Итого": 6}
        review = record_table_reading(self.path, header_row=2, data_rows=rows, reason="Comment and changed header")
        self.assertEqual(review["matched_cells"], 11)
        self.assertEqual(review["compared_cells"], 12)
        self.assertEqual(sha(self.path / "bi-assessment.json"), primary)
        self.review()
        summary = inspect_attempt(self.path)
        self.assertFalse(summary["pending"])
        self.assertEqual(summary["checks"]["csv_matched_cells"], 11)
        self.assertEqual(summary["checks"]["table_status"], "unreadable")
        with self.assertRaises(FileExistsError):
            record_table_reading(self.path, header_row=2, data_rows=rows, reason="Duplicate review")

    def test_bad_mapping_and_quotes_rejected(self):
        with self.assertRaises(ValueError):
            record_table_reading(self.path, header_row=2, data_rows={"web": 4, "retail": 3, "partner": 5, "Итого": 6},
                                 reason="Mapping does not match labels")
        receipt = self.review()
        receipt["criteria"][CRITERIA[0]]["evidence"] = ["This is fabricated"]
        self.write("bi-memo-review.json", receipt)
        with self.assertRaisesRegex(ValueError, "quotation differs"):
            inspect_attempt(self.path)

    def test_archive_binding_and_scope(self):
        self.result["session_verified"] = False
        self.write("result.json", self.result)
        result = inspect_attempt(self.path)
        self.assertEqual(result["pending"], ["session archive unavailable"])
        self.settings["repeat"] = 2
        self.write("settings.json", self.settings)
        with self.assertRaises(ValueError):
            inspect_attempt(self.path)

    def test_backend_reads_saved_verifier_receipt(self):
        self.settings.update(family="ticket_history", case_id="ticket_history")
        self.result.update(self.settings)
        self.write("settings.json", self.settings)
        self.write("result.json", self.result)
        receipt = {"tests_run": 9, "history_passed": False, "regression_passed": True,
                   "failures": ["test_history"], "errors": []}
        self.write("history-results.json", dict(receipt, returncode=1))
        self.save_archive({"./history-results.json": json.dumps(receipt), "./api/server.py": "# fixture\n"})
        checked = inspect_attempt(self.path)
        self.assertFalse(checked["checks"]["history_passed"])
        self.assertTrue(checked["checks"]["regression_passed"])
        self.assertFalse(checked["pending"])

    def test_frontend_build_failure_is_not_browser_verdict(self):
        self.settings.update(family="frontend", case_id="frontend")
        self.result.update(self.settings, build="failed", browser_capture="not_run")
        self.write("settings.json", self.settings)
        self.write("result.json", self.result)
        self.save_archive({"./src/main.tsx": "// fixture\n"})
        checked = inspect_attempt(self.path)
        self.assertEqual(checked["checks"]["build"], "failed")
        self.assertIsNone(checked["checks"]["visual_grade"])
        self.assertNotIn("functional_review", checked["checks"])
        self.assertFalse(checked["pending"])


if __name__ == "__main__":
    unittest.main()
