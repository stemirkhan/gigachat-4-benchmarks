import csv
import json
from pathlib import Path
from statistics import median
import unittest
from xml.etree import ElementTree as ET

from chart_data import CASES, MODELS, PRACTICE, SHELLS, snapshot, token_median


EXPORT = Path(__file__).resolve().parent / "results/series-2026-12-06"
NS = {"s": "http://www.w3.org/2000/svg"}


class FinalFigures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with (EXPORT / "measurements.csv").open(newline="") as stream:
            cls.rows = list(csv.DictReader(stream))
        cls.data = snapshot(EXPORT)

    def check_group(self, actual, rows):
        self.assertEqual(actual["n"], len(rows))
        self.assertEqual(actual["passed"], sum(r["outcome"] == "passed" for r in rows))
        for label, field in (("input", "input_tokens_total"), ("output", "output_tokens_recorded")):
            self.assertEqual(actual[label]["median"], median(int(r[field]) for r in rows))
            self.assertEqual(actual[label]["measured"], len(rows))
        self.assertEqual(actual["seconds"], median(float(r["duration_s"]) for r in rows))
        self.assertEqual(actual["requests"], median(int(r["model_requests"]) for r in rows))

    def test_published_snapshot_reproduces_the_balanced_csv_groups(self):
        self.assertEqual(self.data, json.loads((EXPORT / "charts/plot-data.json").read_text()))
        for model in MODELS:
            model_rows = [r for r in self.rows if r["model"] == model]
            for case in CASES:
                rows = [r for r in model_rows if case in (r["family"], r["case_id"])]
                self.check_group(self.data["cases"][case][model], rows)
            for agent in SHELLS:
                group = self.data["shells"][agent][model]
                rows = [r for r in model_rows if r["agent"] == agent and r["family"] != "swe"]
                self.assertEqual(len(rows), 10)
                self.check_group(group, rows)
                for case in PRACTICE:
                    repeats = [r for r in rows if r["case_id"] == case]
                    self.assertEqual(sorted(r["repeat"] for r in repeats), ["1", "2"])
                    self.check_group(group["cells"][case], repeats)

    def test_missing_counter_is_distinct_from_reported_zero(self):
        unavailable = [{"tokens": "300", "ok": "False"}, {"tokens": "", "ok": "True"}]
        self.assertEqual(token_median(unavailable, "tokens", "ok"), {"median": None, "measured": 0})
        self.assertEqual(token_median(unavailable + [{"tokens": "0", "ok": "True"}], "tokens", "ok"),
                         {"median": 0, "measured": 1})

    def test_each_time_and_request_point_refers_to_one_practical_attempt(self):
        expected = {}
        for row in self.rows:
            if row["family"] != "swe":
                expected[row["attempt_id"], "seconds"] = float(row["duration_s"]) / 60
                expected[row["attempt_id"], "requests"] = int(row["model_requests"])
        svg = ET.parse(EXPORT / "charts/time-and-requests.svg")
        markers = svg.findall(".//s:circle[@data-run]", NS)
        self.assertEqual(len(markers), len(expected))
        for dot in markers:
            value = expected.pop((dot.get("data-run"), dot.get("data-field")))
            self.assertAlmostEqual(float(dot.get("data-value")), value)
        self.assertFalse(expected)

    def test_technical_bars_do_not_add_retries_to_the_main_results(self):
        for model in MODELS:
            rows = [r for r in self.rows if r["model"] == model]
            for phase, prefix in (("comparison", ""), ("technical", "technical_")):
                actual = self.data["resources"][phase][model]
                for label, field in (("seconds", "duration_s"), ("requests", "model_requests")):
                    self.assertAlmostEqual(actual[label], sum(float(v) for r in rows if (v := r[prefix + field])))


if __name__ == "__main__":
    unittest.main()
