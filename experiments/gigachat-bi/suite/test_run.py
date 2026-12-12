import copy
from contextlib import nullcontext, redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
from io import StringIO
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


SUITE = Path(__file__).resolve().parent
sys.path.insert(0, str(SUITE))
spec = importlib.util.spec_from_file_location("suite_run_under_test", SUITE / "run.py")
suite_run = importlib.util.module_from_spec(spec)
spec.loader.exec_module(suite_run)

from cases import CASE_IDS, QUESTION, SETUP_CASE_ID, generate
from score import check_fields


class FrozenScheduleTests(unittest.TestCase):
    def test_every_selected_shell_receives_all_cases_and_repeats(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".work").mkdir()
            folder = root / "suite"
            suite_run.prepare_inputs(folder)
            calls = []
            def attempt(params, agent, task, *, nonce=None, **kwargs):
                path = root / f"attempt-{len(calls)}"
                path.mkdir()
                (path / "session.json").write_text("{}")
                self.assertTrue(params.reasoning)
                calls.append((agent, nonce is not None, kwargs.get("case", {}).get("case_id"), kwargs.get("repeat")))
                return path, {"status": "finished", "ready": True, "structured_pass": True}
            selected = ("pi", "opencode", "dsh", "hermes", "goose")
            with (patch.object(suite_run, "ROOT", root), patch.object(suite_run, "private_services", nullcontext),
                  patch.object(suite_run, "install", return_value={}), patch.object(suite_run, "run_attempt", side_effect=attempt),
                  redirect_stdout(StringIO())):
                passed = suite_run.run_series(folder, "gigachat", "smoke",
                    datetime.now(timezone.utc) + timedelta(hours=1), agents=selected, reasoning=True)
            self.assertTrue(passed)
            measured = {(agent, case, repeat) for agent, probe, case, repeat in calls if not probe}
            expected = {(agent, case, repeat) for agent in selected for case in CASE_IDS for repeat in (1, 2)}
            self.assertEqual(measured, expected)
            self.assertEqual(len(calls), 35)
            with (patch.object(suite_run, "ROOT", root), patch.object(suite_run, "private_services", nullcontext),
                  patch.object(suite_run, "install", return_value={}), patch.object(suite_run, "run_attempt", side_effect=attempt),
                  redirect_stdout(StringIO())):
                passed = suite_run.run_series(folder, "gigachat", "smoke",
                    datetime.now(timezone.utc) + timedelta(hours=1), agents=selected, reasoning=True,
                    case_ids=[CASE_IDS[0]], repeats=1)
            self.assertTrue(passed)
            measured = {(agent, case, repeat) for agent, probe, case, repeat in calls[35:] if not probe}
            self.assertEqual(measured, {(agent, CASE_IDS[0], 1) for agent in selected})
            self.assertEqual(len(calls), 45)

    def test_schedule_changes_fail_before_model_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            plan = suite_run.prepare_inputs(folder)
            self.assertEqual(suite_run.verify_inputs(folder), plan)
            for field, value in (("repeats", 3), ("agents", ["pi"]), ("reasoning_modes", [False]),
                                 ("cases", ["case-03"])):
                changed = {**plan, field: value}
                (folder / "plan.json").write_text(json.dumps(changed))
                with self.assertRaises(ValueError):
                    suite_run.verify_inputs(folder)
            (folder / "plan.json").write_text(json.dumps(plan))
            case = folder / "cases/case-01.json"
            case.write_text(case.read_text() + " ")
            with self.assertRaises(ValueError):
                suite_run.verify_inputs(folder)

    def test_second_series_cannot_switch_active_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".work").mkdir()
            def nested(*args):
                with self.assertRaises(BlockingIOError):
                    suite_run.run_series(*args)
                return True
            with patch.object(suite_run, "ROOT", root), patch.object(suite_run, "_run_series", side_effect=nested):
                self.assertTrue(suite_run.run_series(root, "gigachat", "smoke", None))


class ControlInputTests(unittest.TestCase):
    def test_prompt_uses_only_task_sql_and_source_tables(self):
        case = generate(SETUP_CASE_ID)
        case["expected"]["host_only"] = "EVALUATOR_SENTINEL_1907"
        case["explanation_criteria"] = ["CRITERIA_SENTINEL_4081"]
        snapshot = suite_run.control_input(case)
        prompt = snapshot["prompt"]
        self.assertIn(QUESTION, prompt)
        self.assertIn(case["report_sql"], prompt)
        for table, rows in case["tables"].items():
            self.assertIn(f"public.{table} (CSV)", prompt)
            self.assertIn(str(next(iter(rows[0].values()))), prompt)
        self.assertNotIn("EVALUATOR_SENTINEL_1907", prompt)
        self.assertNotIn("CRITERIA_SENTINEL_4081", prompt)
        self.assertEqual(snapshot["expected"], case["expected"])
        self.assertEqual(snapshot["case_id"], case["case_id"])
        self.assertEqual(snapshot["prompt_sha256"], hashlib.sha256(prompt.encode()).hexdigest())

    def test_incomplete_case_task_and_answer_schema_agree(self):
        case = generate(CASE_IDS[2])
        expected = case["expected"]
        self.assertEqual(set(expected), {
            "actual_october_rub", "actual_november_rub", "actual_change_pct", "report_october_rub",
            "report_november_rub", "report_verdict", "discrepancy_rub", "evidence_ids",
        })
        for field in expected:
            self.assertIn(field, QUESTION)
        for field in ("actual_november_rub", "actual_change_pct", "discrepancy_rub"):
            self.assertIsNone(expected[field])
        self.assertEqual(expected["report_verdict"], "incomplete")
        snapshot = suite_run.control_input(case)
        self.assertIn("loaded_through", snapshot["prompt"])
        self.assertEqual(snapshot["expected"], expected)


class ReasoningSelectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)

    def measurements(self, off, on):
        for mode, results in (("off", off), ("on", on)):
            for model, row in zip(("gigachat", "qwen"), results):
                folder = self.folder / f"{model}-setup-{mode}"
                folder.mkdir()
                values = {"status": "finished", "structured_pass": row[0], "duration_s": row[1]}
                if len(row) == 3:
                    values["status"] = row[2]
                (folder / "result.json").write_text(json.dumps(values))

    def select(self):
        result = suite_run.choose_reasoning(self.folder)
        self.assertEqual(json.loads((self.folder / "selection.json").read_text()), result)
        self.assertTrue(result["selected_before_test"])
        return result

    def test_highest_correct_count_precedes_speed(self):
        self.measurements(off=((False, 1), (True, 1)), on=((True, 20), (True, 30)))
        result = self.select()
        self.assertTrue(result["reasoning"])
        self.assertEqual([row["correct"] for row in result["measurements"]], [1, 2])

    def test_combined_time_breaks_equal_accuracy(self):
        self.measurements(off=((True, 5), (True, 9)), on=((True, 4), (True, 4)))
        self.assertTrue(self.select()["reasoning"])

    def test_exact_tie_chooses_off(self):
        self.measurements(off=((True, 6), (True, 6)), on=((True, 5), (True, 7)))
        self.assertFalse(self.select()["reasoning"])

    def test_dry_run_cannot_select_a_mode(self):
        self.measurements(off=((True, 1, "dry_run"), (True, 1)), on=((True, 2), (True, 2)))
        with self.assertRaisesRegex(ValueError, "real model responses"):
            suite_run.choose_reasoning(self.folder)
        self.assertFalse((self.folder / "selection.json").exists())

    def test_wrong_setup_answers_are_recorded_without_blocking_the_test(self):
        self.measurements(off=((False, 1), (False, 1)), on=((False, 2), (False, 2)))
        selected = suite_run.choose_reasoning(self.folder)
        self.assertFalse(selected["reasoning"])
        self.assertTrue(all(row["correct"] == 0 for row in selected["measurements"]))

    def test_fast_api_errors_do_not_select_an_unusable_mode(self):
        self.measurements(off=((False, 0.1, "http_error"), (False, 0.1, "error")),
                          on=((False, 30), (False, 40)))
        self.assertTrue(suite_run.choose_reasoning(self.folder)["reasoning"])


class SuiteScoreTests(unittest.TestCase):
    def test_all_generated_answers_pass_generic_numeric_checks(self):
        for case_id in (*CASE_IDS, SETUP_CASE_ID):
            expected = generate(case_id)["expected"]
            with self.subTest(case_id=case_id):
                self.assertTrue(all(check_fields(copy.deepcopy(expected), expected).values()))

    def test_percentage_tolerance_and_boolean_rejection(self):
        expected = generate(CASE_IDS[1])["expected"]
        answer = copy.deepcopy(expected)
        answer["actual_change_pct"] += 0.009
        self.assertTrue(check_fields(answer, expected)["actual_change_pct"])
        answer["actual_change_pct"] += 0.011
        self.assertFalse(check_fields(answer, expected)["actual_change_pct"])
        answer = copy.deepcopy(expected)
        answer["discrepancy_rub"] = False  # bool compares equal to zero in Python.
        self.assertFalse(check_fields(answer, expected)["discrepancy_rub"])
        answer["actual_change_pct"] = float("nan")
        self.assertFalse(check_fields(answer, expected)["actual_change_pct"])

    def test_unknown_values_must_be_explicit_null(self):
        expected = generate(CASE_IDS[2])["expected"]
        answer = copy.deepcopy(expected)
        self.assertTrue(all(check_fields(answer, expected).values()))
        del answer["actual_november_rub"]
        self.assertFalse(check_fields(answer, expected)["actual_november_rub"])
        answer["actual_november_rub"] = 0
        self.assertFalse(check_fields(answer, expected)["actual_november_rub"])

    def test_evidence_is_an_exact_unordered_set_without_duplicates(self):
        expected = generate(CASE_IDS[0])["expected"]
        answer = copy.deepcopy(expected)
        self.assertEqual(len(answer["evidence_ids"]), 3)
        answer["evidence_ids"].reverse()
        self.assertTrue(check_fields(answer, expected)["evidence_ids"])
        for ids in (answer["evidence_ids"] + ["P-unrelated"], answer["evidence_ids"][:-1],
                    [answer["evidence_ids"][0]] * 3):
            answer["evidence_ids"] = ids
            self.assertFalse(check_fields(answer, expected)["evidence_ids"])


if __name__ == "__main__":
    unittest.main()
