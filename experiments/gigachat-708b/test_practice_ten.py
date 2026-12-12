import unittest
from unittest.mock import patch

import practice_ten as extension
import practice_finish as continuation


class DecemberExtension(unittest.TestCase):
    def test_every_requested_repeat_occurs_once(self):
        rows = extension.plan()
        practice = [row for group in extension.practical_groups(rows) for row in group]
        swe = [row for pair in extension.swe_groups(rows) for row in pair]
        self.assertEqual(len(practice), 240)
        self.assertEqual(len(swe), 32)
        self.assertEqual(len({extension.series.key(row) for row in practice + swe}), 272)
        self.assertEqual(set(map(extension.series.key, rows)), set(map(extension.series.key, practice + swe)))
        self.assertEqual({row["repeat"] for row in practice}, set(range(3, 11)))
        self.assertEqual({row["repeat"] for row in swe}, set(range(2, 10)))
        for group in extension.practical_groups(rows):
            self.assertEqual(len({row["case_id"] for row in group if row["family"] == "bi"}), 1)
        for wave in extension.swe_groups(rows):
            self.assertEqual({row["model"] for row in wave}, set(extension.attempt.MODELS))
            self.assertEqual({row["case_id"] for row in wave}, set(extension.SWE))

    def test_swe_cannot_start_before_practical_assessment(self):
        with patch.object(extension, "prepare", return_value=(extension.plan(), {})), \
                patch.object(extension, "swe_deferred", return_value=False), \
                patch("practice_report.practice_ready", return_value=False), \
                patch.object(extension.pairs, "isolated_services") as services:
            with self.assertRaisesRegex(RuntimeError, "300 practical conditions"):
                extension.run("swe", 2)
            services.assert_not_called()

    def test_completed_incorrect_answer_is_not_repeated(self):
        row = extension.plan()[0]
        history = [{**row, "status": "finished", "agent_started": True, "session_verified": True,
                    "visible_final": True, "table_status": "mismatch"}]
        self.assertEqual(extension.pending([row], {extension.series.key(row): history}), [])

    def test_running_worker_blocks_following_stages(self):
        with patch.object(continuation, "pool_idle", return_value=False), \
                patch.object(continuation, "additional") as bonus, patch.object(extension, "run") as swe:
            self.assertIn("active", continuation.advance(2))
            bonus.assert_not_called()
            swe.assert_not_called()

    def test_extra_practical_review_finishes_before_swe(self):
        report = {"practice_complete": True, "swe": {"evaluated": 4}}
        with patch.object(continuation, "pool_idle", return_value=True), \
                patch.object(extension, "swe_deferred", return_value=False), \
                patch.object(extension, "extra_stopped", return_value=False), \
                patch.object(continuation, "write_report", return_value=report), \
                patch.object(continuation, "additional", return_value={"awaiting_review": "practice-extra-r11"}), \
                patch.object(extension, "run") as swe:
            self.assertIn("practice-extra-r11", continuation.advance(2))
            swe.assert_not_called()

    def test_user_deferral_blocks_swe_at_the_runner_entrypoint(self):
        with patch.object(extension, "swe_deferred", return_value=True), \
                patch.object(extension, "prepare") as prepare:
            with self.assertRaisesRegex(RuntimeError, "deferred by the user"):
                extension.run("swe", 2)
            prepare.assert_not_called()


if __name__ == "__main__":
    unittest.main()
