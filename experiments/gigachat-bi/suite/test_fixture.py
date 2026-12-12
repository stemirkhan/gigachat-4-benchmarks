import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import fixture
from cases import CASE_IDS, SETUP_CASE_ID, generate


class FixtureTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.case_path = self.root / "case.json"
        self.case = generate(SETUP_CASE_ID)
        self.case_path.write_bytes(fixture.encoded(self.case))
        self.real_sandbox_check = fixture.require_idle_sandbox
        sandbox_check = patch.object(fixture, "require_idle_sandbox")
        self.sandbox_check = sandbox_check.start()
        self.addCleanup(sandbox_check.stop)

    def test_prepare_freezes_all_cases_and_rejects_changed_content(self):
        out = self.root / "prepared"
        first = fixture.prepare(out)
        self.assertEqual(first, fixture.prepare(out))
        self.assertEqual({row["case_id"] for row in first["cases"]}, {*CASE_IDS, SETUP_CASE_ID})
        for row in first["cases"]:
            self.assertEqual(row["sha256"], fixture.sha256(out / row["file"]))
            self.assertEqual((out / row["file"]).stat().st_mode & 0o777, 0o600)
        item = out / first["cases"][0]["file"]
        item.write_text("changed")
        with self.assertRaises(ValueError):
            fixture.prepare(out)
        self.assertEqual(item.read_text(), "changed")

    def test_one_analytics_transaction_preserves_literals_and_validates_tables(self):
        self.case["tables"]["orders"][0]["channel"] = "customer's channel"
        sql = fixture.analytics_sql(fixture.validate(self.case))
        self.assertTrue(sql.startswith("BEGIN;\n"))
        self.assertTrue(sql.endswith("COMMIT;"))
        self.assertIn("customer''s channel", sql)
        self.assertLess(sql.index('INSERT INTO public."orders"'), sql.index('INSERT INTO public."payments"'))
        self.assertIn("GRANT SELECT", sql)
        self.case["tables"]["unmanaged"] = []
        with self.assertRaises(ValueError):
            fixture.validate(self.case)

    def test_metadata_never_receives_evaluator_answer_or_case_name(self):
        self.case["expected"]["secret_marker"] = "host-only-needle"
        receipt = {"database_id": 1, "chart_id": 1, "dashboard_id": 1, "dataset_ids": {"orders": 1}}
        response = Mock(stdout="startup logs\nSUITE_METADATA_JSON=" + json.dumps(receipt) + "\n")
        with patch.object(fixture, "compose", return_value=response) as run:
            self.assertEqual(fixture.install_metadata(self.case), receipt)
        sent = run.call_args.kwargs["input"]
        self.assertNotIn("host-only-needle", sent)
        self.assertNotIn(SETUP_CASE_ID, sent)
        self.assertNotIn("explanation_criteria", sent)

    def test_failed_install_restores_both_databases_before_app_restart(self):
        events = []
        backup = self.root / "backups" / "initial"
        with (patch.object(fixture, "WORK", self.root),
              patch.object(fixture, "BACKUPS", backup.parent),
              patch.object(fixture, "running_apps", return_value=["web", "mcp"]),
              patch.object(fixture, "stop_apps", side_effect=lambda _: events.append("stop")),
              patch.object(fixture, "snapshot", side_effect=lambda _: events.append("backup") or backup),
              patch.object(fixture, "install_analytics", side_effect=lambda _: events.append("analytics")),
              patch.object(fixture, "install_metadata", side_effect=RuntimeError("metadata failed")),
              patch.object(fixture, "restore_databases", side_effect=lambda _: events.append("restore")),
              patch.object(fixture, "start_apps", side_effect=lambda _: events.append("start"))):
            with self.assertRaisesRegex(RuntimeError, "metadata failed"):
                fixture.install(self.case_path)
        self.assertEqual(events, ["stop", "backup", "analytics", "restore", "start"])

    def test_failed_recovery_keeps_app_listeners_stopped(self):
        with (patch.object(fixture, "WORK", self.root), patch.object(fixture, "BACKUPS", self.root / "backups"),
              patch.object(fixture, "running_apps", return_value=["web", "mcp"]),
              patch.object(fixture, "stop_apps"), patch.object(fixture, "snapshot", return_value=self.root),
              patch.object(fixture, "install_analytics", side_effect=RuntimeError("failed write")),
              patch.object(fixture, "restore_databases", side_effect=RuntimeError("failed recovery")),
              patch.object(fixture, "start_apps") as start):
            with self.assertRaisesRegex(RuntimeError, "failed recovery"):
                fixture.install(self.case_path)
            start.assert_not_called()

    def test_backup_integrity_is_checked_before_restore(self):
        backup = self.root / "backup"
        backup.mkdir()
        for database in fixture.DATABASES:
            (backup / f"{database}.dump").write_bytes(b"unchanged database")
        fixture.immutable_json(backup / "manifest.json", {"sha256": {
            f"{name}.dump": fixture.sha256(backup / f"{name}.dump") for name in fixture.DATABASES}})
        fixture.verify_backup(backup)
        (backup / "analytics.dump").write_bytes(b"broken")
        with patch.object(fixture, "stop_apps") as stop, self.assertRaises(ValueError):
            fixture.restore(backup)
        stop.assert_not_called()

    def test_started_mcp_is_ready_on_protocol_rejection_but_connection_failure_retries(self):
        opener = Mock()
        opener.open.side_effect = [ConnectionRefusedError(), HTTPError("http://lab/mcp", 406,
                                                                      "Not Acceptable", {}, None)]
        with patch.object(fixture, "build_opener", return_value=opener), patch.object(fixture.time, "sleep"):
            fixture.wait_apps(["mcp"])
        self.assertEqual(opener.open.call_count, 2)

    def test_active_sandbox_blocks_install_and_restore_before_app_mutations(self):
        self.sandbox_check.side_effect = RuntimeError("Finish the active agent sandbox")
        with (patch.object(fixture, "WORK", self.root), patch.object(fixture, "verify_backup"),
              patch.object(fixture, "stop_apps") as stop, patch.object(fixture, "snapshot") as snapshot):
            for function, argument in ((fixture.install, self.case_path), (fixture.restore, self.root / "backup")):
                with self.subTest(action=function.__name__), self.assertRaisesRegex(RuntimeError, "active agent sandbox"):
                    function(argument)
            stop.assert_not_called()
            snapshot.assert_not_called()

    def test_sandbox_guard_uses_private_runtime_and_stops_on_active_box(self):
        with patch.object(fixture.subprocess, "run", return_value=Mock(stdout="sandbox-active\n")) as run:
            with self.assertRaisesRegex(RuntimeError, "sandbox-active"):
                self.real_sandbox_check()
        argv = run.call_args.args[0]
        self.assertIn("network=gigachat-agent-net", argv)
        self.assertIn("name=sandbox-", argv)
        self.assertEqual(run.call_args.kwargs["env"]["CONTAINERS_CONF_OVERRIDE"],
                         str(fixture.ROOT / "sandbox/.work/podman.conf"))

    def test_sandbox_guard_checks_both_parallel_networks(self):
        boxes = [Mock(stdout=""), Mock(stdout=""), Mock(stdout="sandbox-second-lane\n")]
        with patch.object(fixture.subprocess, "run", side_effect=boxes) as run:
            with self.assertRaisesRegex(RuntimeError, "sandbox-second-lane"):
                self.real_sandbox_check()
        self.assertIn("network=gigachat-agent-net-1", run.call_args_list[1].args[0])
        self.assertIn("network=gigachat-agent-net-2", run.call_args_list[2].args[0])


if __name__ == "__main__":
    unittest.main()
