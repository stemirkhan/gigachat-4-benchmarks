import csv
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import practice_extra_report as extra


class ExtraReportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.attempts = self.root / "attempts"
        self.attempts.mkdir()
        self.primary = self.root / "practice-ten"
        self.primary.mkdir()

    def test_round_names_and_exact_denominators(self):
        for name, section, repeat, expected in (("practice-extra-r11", "practice", 11, 30),
                                                ("swe-extra-r10", "swe", 10, 4),
                                                ("practice-extra-r100", "practice", 100, 30)):
            actual_section, actual_repeat, keys = extra.round_plan(name)
            self.assertEqual((actual_section, actual_repeat, len(keys)), (section, repeat, expected))
            self.assertEqual({identity[-1] for identity in keys}, {repeat})
            self.assertEqual(len(set(keys)), expected)
        for name in ("practice-ten", "practice-extra-r10", "practice-extra-r011", "swe-extra-r09", "swe-extra-r9"):
            with self.assertRaises(ValueError):
                extra.round_plan(name)

    def test_extra_reports_are_separate_and_require_every_verified_condition(self):
        sentinel = self.primary / "baseline.json"
        sentinel.write_text("original main receipt")
        def verified(row, *_args):
            return {**row, "outcome": "passed", "archive_verified": True, "review_verified": True}
        with patch.object(extra, "frozen_inputs", return_value=({}, {}, {}, {})), \
                patch.object(extra.primary, "verify_episode", side_effect=verified):
            for name, count in (("practice-extra-r11", 30), ("swe-extra-r10", 4)):
                run = self.root / name
                run.mkdir()
                _, _, keys = extra.round_plan(name)
                plan = [dict(zip(extra.primary.hosted.IDENTITY, key)) for key in keys]
                (run / "plan.json").write_text(json.dumps(plan))
                ledger = run / "episodes.jsonl"
                rows = [{**row, "attempt": str(self.attempts / f"hosted-{name}-{index}")} for index, row in enumerate(plan)]
                ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
                data = extra.extra_report(run, self.primary, attempts=self.attempts)
                self.assertTrue(data["ready"])
                self.assertEqual(data["evaluated"], count)
                self.assertEqual({p.name for p in (run / "report").iterdir()},
                                 {"README.md", "measurements.csv", "episodes.csv", "summary.json"})
                with (run / "report/measurements.csv").open(newline="") as source:
                    self.assertEqual(len(list(csv.DictReader(source))), count)
                ledger.write_text("".join(json.dumps(row) + "\n" for row in rows[:-1]))
                data = extra.make_extra_report(run, self.primary, attempts=self.attempts)
                self.assertFalse(data["ready"])
                self.assertEqual(data["evaluated"], count - 1)
                ledger.write_text("".join(json.dumps(row) + "\n" for row in rows + rows[:1]))
                self.assertFalse(extra.make_extra_report(run, self.primary, attempts=self.attempts)["ready"])
        self.assertEqual(sentinel.read_text(), "original main receipt")
        self.assertEqual(list(self.primary.iterdir()), [sentinel])

    def test_wrong_plan_rejects_readiness_even_if_ledger_has_all_conditions(self):
        run = self.root / "swe-extra-r10"
        run.mkdir()
        _, _, keys = extra.round_plan(run.name)
        plan = [dict(zip(extra.primary.hosted.IDENTITY, key)) for key in keys]
        (run / "plan.json").write_text(json.dumps(plan[:-1] + [{**plan[-1], "repeat": 11}]))
        rows = [{**row, "attempt": str(self.attempts / f"hosted-{index}")} for index, row in enumerate(plan)]
        (run / "episodes.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
        with patch.object(extra, "frozen_inputs", return_value=({}, {}, {}, {})), \
                patch.object(extra.primary, "verify_episode", side_effect=lambda row, *_a: {**row, "outcome": "passed"}):
            result = extra.make_extra_report(run, self.primary, attempts=self.attempts)
            self.assertFalse(result["ready"])
            self.assertTrue(result["issues"])


if __name__ == "__main__":
    unittest.main()
