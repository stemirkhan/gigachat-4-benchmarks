import csv
from io import BytesIO, StringIO
import json
from pathlib import Path
import sqlite3
import tarfile
import tempfile
import unittest

import casepack as bi


def sql_control(case):
    with sqlite3.connect(":memory:") as db:
        db.execute("ATTACH ':memory:' AS public")
        for name, rows in case["tables"].items():
            fields = bi.cases.TABLE_TYPES[name]
            db.execute(f"CREATE TABLE public.{name} (" + ", ".join(f"{k} {v}" for k, v in fields.items()) + ")")
            db.executemany(f"INSERT INTO public.{name} VALUES (" + ",".join("?" for _ in fields) + ")",
                           (tuple(r[k] for k in fields) for r in rows))
        dashboard = dict(db.execute(case["report_sql"]))
        channels = db.execute("""
            WITH cutoff AS (
                SELECT min(substr(loaded_through, 9, 2)) AS day
                FROM public.ingestion_runs
                WHERE dataset_name = 'payments' AND (status <> 'completed' OR loaded_through < period_end)
            ), counted AS (
                SELECT o.channel, substr(p.posted_on, 1, 7) AS month,
                       CASE WHEN p.operation = 'refund' THEN -p.amount_rub ELSE p.amount_rub END AS net
                FROM public.payments p JOIN public.orders o ON o.order_id = p.order_id CROSS JOIN cutoff
                WHERE p.status = 'posted' AND (cutoff.day IS NULL OR substr(p.posted_on, 9, 2) <= cutoff.day)
            )
            SELECT channel, sum(net) FILTER (WHERE month='2025-10'), sum(net) FILTER (WHERE month='2025-11')
            FROM counted GROUP BY channel
        """).fetchall()
    return dashboard, {k: [a, b, b - a] for k, a, b in channels}


def filled_table(expected):
    f = StringIO()
    writer = csv.writer(f)
    writer.writerow(next(csv.reader(StringIO((bi.PUBLIC / "sverka.csv").read_text()))))
    for channel, values in expected["table"].items():
        writer.writerow([channel, *values])
    return f.getvalue()


class BriefTests(unittest.TestCase):
    def test_decisions_and_channel_values_against_independent_queries(self):
        examples = {"case-01": ("incorrect", -17350, -39500, "retail", -116125),
                    "case-02": ("valid", 0, -2473700, "retail", -992625),
                    "case-03": ("incomplete", None, -1436750, "partner", -769425)}
        for name in (*bi.cases.CASE_IDS, bi.cases.SETUP_CASE_ID):
            with self.subTest(case=name):
                case = bi.cases.generate(name)
                expected = bi.reference(case)
                dashboard, channels = sql_control(case)
                self.assertEqual(channels, {k: v for k, v in expected["table"].items() if k != "Итого"})
                self.assertEqual(dashboard["2025-11"], expected["report_november_rub"])
                self.assertEqual(expected["table"]["Итого"], list(map(sum, zip(*channels.values()))))
                if name in examples:
                    verdict, discrepancy, change, worst, impact = examples[name]
                    self.assertEqual((expected["report_verdict"], expected["actual_minus_report_rub"]),
                                     (verdict, discrepancy))
                    self.assertEqual(expected["table"]["Итого"][2], change)
                    self.assertEqual(expected["largest_decline_channels"], [worst])
                    self.assertEqual(expected["table"][worst][2], impact)
                if name == "case-03":
                    self.assertIsNone(expected["november_month_total_rub"])
                    self.assertEqual(expected["comparison_through"], {"2025-10": "2025-10-20", "2025-11": "2025-11-20"})
                    self.assertEqual(expected["comparison_change_pct"], "-20.34")

    def test_round_trip_separates_artifacts_missing_export_and_pending_human_review(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pack, attempt = root / "pack", root / "attempt"
            attempt.mkdir()
            bi.prepare(pack)
            self.assertEqual(set(p.name for p in (pack / "public").iterdir()), set(bi.INPUTS))
            self.assertEqual(bi.prepare(pack), pack / "manifest.json")
            case_id = "case-02"
            actual = bi.assess(pack, case_id, attempt)
            self.assertEqual(actual["table"]["status"], "archive_unavailable")
            expected = bi.load(pack / "private/answers" / f"{case_id}.json")
            table = filled_table(expected)
            with tarfile.open(attempt / "session.tar.gz", "w:gz") as bundle:
                for name, text in (("./sverka.csv", table), ("./brief.md", "Текст на проверку.")):
                    content = text.encode()
                    info = tarfile.TarInfo(name)
                    info.size = len(content)
                    bundle.addfile(info, BytesIO(content))
            actual = bi.assess(pack, case_id, attempt)
            self.assertEqual(actual["table"]["status"], "match")
            self.assertEqual((actual["memo"]["source"], actual["memo"]["review"]), ("brief.md", "pending"))
            (attempt / "settings.json").write_text(json.dumps({"case_id": "case-03"}))
            with self.assertRaises(ValueError):
                bi.assess(pack, case_id, attempt)
            (pack / "public/task.md").write_text("changed")
            with self.assertRaisesRegex(ValueError, "Frozen input changed"):
                bi.assess(pack, case_id, attempt)

    def test_wrong_numbers_blanks_and_duplicate_rows_cannot_pass(self):
        template = (bi.PUBLIC / "sverka.csv").read_text()
        for case_id in bi.cases.CASE_IDS:
            with self.subTest(case=case_id):
                expected = bi.reference(bi.cases.generate(case_id))
                table = filled_table(expected)
                self.assertEqual(bi.table_result(table, expected["table"], template)["status"], "match")
                self.assertEqual(bi.table_result(template, expected["table"], template)["status"], "mismatch")
                self.assertEqual(bi.table_result(table + "retail,0,0,0\n", expected["table"], template)["status"], "unreadable")
                wrong = table.replace(str(expected["table"]["Итого"][0]), "99999999")
                self.assertEqual(bi.table_result(wrong, expected["table"], template)["status"], "mismatch")


if __name__ == "__main__":
    unittest.main()
