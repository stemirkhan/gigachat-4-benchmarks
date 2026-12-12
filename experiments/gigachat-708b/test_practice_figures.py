import csv
import json
from pathlib import Path
import tempfile
import unittest
from xml.etree import ElementTree as ET

import practice_figures as figures
import practice_report as report


def fixture(source, *, complete=True, swe_complete=False):
    source.mkdir()
    rows = []
    for i, key in enumerate(report.universe(historical=True) + report.universe()):
        row = dict(zip(report.hosted.IDENTITY, key))
        repeat = row["repeat"]
        measured = repeat % 2 == 0
        row.update(cohort="historical" if repeat <= (1 if row["family"] == "swe" else 2) else "additional",
                   outcome="failed" if repeat % 3 == 0 else "passed", attempt_id=f"hosted-fixture-{i}",
                   archive_verified=True, review_verified=True, image_match=True,
                   duration_s=60 * repeat, model_requests=repeat,
                   input_tokens_total=repeat * 1_000_000, input_counters_available=measured,
                   output_tokens_recorded=repeat * 1_000, usage_complete=True, timing_mode="sequential")
        if row["family"] == "swe" and not swe_complete and repeat > 1:
            row.update(outcome="not_run", archive_verified=None, review_verified=None, image_match=None, attempt_id=None)
        rows.append(row)
    if not complete:
        rows[0]["outcome"] = "review_pending"
    table_path = source / "measurements.csv"
    with table_path.open("w", newline="") as result:
        writer = csv.DictWriter(result, fieldnames=report.CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    summary = {"practice_complete": complete, "issues": [], "warnings": [],
               "practice": report.panel([r for r in rows if r["family"] != "swe"]),
               "swe": report.panel([r for r in rows if r["family"] == "swe"]),
               "provenance": {"measurements_sha256": figures.style.sha(table_path)}}
    (source / "summary.json").write_text(json.dumps(summary))


class FigureTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "synthetic-fixture-report"

    def test_incomplete_report_creates_no_export(self):
        fixture(self.source, complete=False)
        target = self.root / "gallery"
        with self.assertRaisesRegex(ValueError, "300"):
            figures.build(self.source, target)
        self.assertFalse(target.exists())

    def test_snapshot_matches_coverage_and_values(self):
        fixture(self.source)
        data = figures.snapshot(self.source)
        model = report.MODELS[0]
        self.assertEqual(data["quality"]["case-01"]["pi"][model], {"passed": 7, "n": 10})
        self.assertEqual(data["tokens"]["case-01"][model]["input_tokens_total"],
                         {"median": 6_000_000, "measured": 15, "n": 30})
        self.assertEqual(data["tokens"]["case-01"][model]["output_tokens_recorded"],
                         {"median": 5500, "measured": 30, "n": 30})
        self.assertEqual(data["work"]["pi"][model]["duration_s"],
                         {"median": 330, "q1": 180, "q3": 480, "measured": 50, "n": 50})
        self.assertIsNone(data["swe"])
        self.assertNotIn("## Две задачи SWE", figures.markdown(data))
        for generator in (figures.quality_chart, figures.token_chart, figures.work_chart):
            svg = generator(data)
            path = self.root / f"{generator.__name__}.svg"
            svg.write(path)
            ET.parse(path)

    def test_swe_table_requires_completed_audit(self):
        fixture(self.source, swe_complete=True)
        data = figures.snapshot(self.source)
        self.assertTrue(all(result == {"passed": 6, "n": 9} for group in data["swe"].values() for result in group.values()))
        self.assertIn("## Две задачи SWE", figures.markdown(data))
        path = self.source / "summary.json"
        summary = json.loads(path.read_text())
        summary["issues"] = ["SWE fixture integrity finding"]
        path.write_text(json.dumps(summary))
        self.assertIsNone(figures.snapshot(self.source)["swe"])

    def test_modified_csv_is_rejected(self):
        fixture(self.source)
        with (self.source / "measurements.csv").open("a") as table:
            table.write("\n")
        with self.assertRaisesRegex(ValueError, "сумма"):
            figures.snapshot(self.source)


if __name__ == "__main__":
    unittest.main()
