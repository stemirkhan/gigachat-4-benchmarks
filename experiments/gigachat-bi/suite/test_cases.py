import json
import sqlite3
import unittest

from cases import CASE_IDS, REPORT_SQL, SETUP_CASE_ID, TABLE_TYPES, generate


def database(case):
    connection = sqlite3.connect(":memory:")
    connection.execute("ATTACH DATABASE ':memory:' AS public")
    for table, rows in case["tables"].items():
        columns = TABLE_TYPES[table]
        definitions = ", ".join(f"{name} {kind}" for name, kind in columns.items())
        connection.execute(f"CREATE TABLE public.{table} ({definitions})")
        names = ", ".join(columns)
        parameters = ", ".join("?" for _ in columns)
        connection.executemany(f"INSERT INTO public.{table} ({names}) VALUES ({parameters})",
                               [tuple(row[name] for name in columns) for row in rows])
    return connection


class CaseTests(unittest.TestCase):
    def test_fixed_instances_are_deterministic_and_large(self):
        for case_id in CASE_IDS:
            case = generate(case_id)
            self.assertEqual(json.dumps(case, sort_keys=True), json.dumps(generate(case_id), sort_keys=True))
            self.assertGreaterEqual(len(case["tables"]["payments"]), 3000)
            self.assertEqual(case["title"], "Платежи по месяцам")
            rows = case["tables"]["payments"]
            self.assertEqual(len({row["payment_id"] for row in rows}), len(rows))
            self.assertEqual({row["status"] for row in rows}, {"posted", "failed", "pending"})
            self.assertEqual({row["operation"] for row in rows}, {"payment", "refund"})
            self.assertTrue(all(type(row["amount_rub"]) is int and row["amount_rub"] > 0 for row in rows))

    def test_sql_independently_verifies_report_and_raw_totals(self):
        for case_id in (*CASE_IDS, SETUP_CASE_ID):
            case = generate(case_id)
            expected = case["expected"]
            with database(case) as connection:
                actual = dict(connection.execute(REPORT_SQL))
                report = dict(connection.execute(case["report_sql"]))
            self.assertEqual(actual["2025-10"], expected["actual_october_rub"])
            self.assertEqual(report["2025-10"], expected["report_october_rub"])
            self.assertEqual(report["2025-11"], expected["report_november_rub"])
            if expected["report_verdict"] != "incomplete":
                self.assertEqual(actual["2025-11"], expected["actual_november_rub"])
                self.assertEqual(actual["2025-11"] - report["2025-11"], expected["discrepancy_rub"])
                change = (actual["2025-11"] - actual["2025-10"]) * 100 / actual["2025-10"]
                self.assertAlmostEqual(change, expected["actual_change_pct"], places=3)

    def test_join_case_has_exactly_three_affected_operations(self):
        case = generate(CASE_IDS[0])
        with database(case) as connection:
            extra = connection.execute("""
                SELECT p.payment_id, p.amount_rub * (COUNT(*) - 1)
                FROM public.payments p JOIN public.order_tags t ON p.order_id=t.order_id
                WHERE p.status='posted' AND SUBSTR(p.posted_on,1,7)='2025-11'
                GROUP BY p.payment_id, p.amount_rub HAVING COUNT(*)>1
            """).fetchall()
        self.assertEqual(sorted(row[0] for row in extra), case["expected"]["evidence_ids"])
        self.assertEqual(len(extra), 3)
        self.assertEqual(-sum(row[1] for row in extra), case["expected"]["discrepancy_rub"])

    def test_valid_case_confirms_decline_without_fabricated_evidence(self):
        case = generate(CASE_IDS[1])
        self.assertEqual(case["expected"]["report_verdict"], "valid")
        self.assertLess(case["expected"]["actual_change_pct"], -10)
        self.assertGreater(case["expected"]["actual_change_pct"], -40)
        self.assertEqual(case["expected"]["discrepancy_rub"], 0)
        self.assertEqual(case["expected"]["evidence_ids"], [])
        self.assertTrue(all(row["status"] == "completed" for row in case["tables"]["ingestion_runs"]))

    def test_incomplete_case_has_no_invented_full_month_total(self):
        case = generate(CASE_IDS[2])
        for field in ("actual_november_rub", "actual_change_pct", "discrepancy_rub"):
            self.assertIsNone(case["expected"][field])
        last = case["tables"]["ingestion_runs"][1]
        self.assertEqual(last["status"], "running")
        self.assertLess(last["loaded_through"], last["period_end"])
        self.assertEqual(case["expected"]["evidence_ids"], [last["run_id"]])
        dates = [row["posted_on"] for row in case["tables"]["payments"] if row["posted_on"].startswith("2025-11")]
        self.assertEqual(max(dates), "2025-11-20")

    def test_setup_uses_other_values_and_cause(self):
        setup = generate(SETUP_CASE_ID)
        self.assertLess(len(setup["tables"]["payments"]), 200)
        self.assertEqual(setup["expected"]["report_verdict"], "incorrect")
        self.assertNotIn("order_tags", setup["tables"])
        self.assertNotEqual(setup["expected"], generate(CASE_IDS[0])["expected"])
        with self.assertRaises(ValueError):
            generate("join_duplicates")


if __name__ == "__main__":
    unittest.main()
