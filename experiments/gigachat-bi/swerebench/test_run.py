import importlib.util
from argparse import Namespace
from contextlib import nullcontext, redirect_stdout
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location("swe_driver_under_test", Path(__file__).with_name("run.py"))
driver = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(driver)


class PatchExportTests(unittest.TestCase):
    def test_export_contains_untracked_and_binary_files_and_applies_to_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, job, output = (root / name for name in ("repo", "job", "output"))
            for path in (repo, job, output):
                path.mkdir()

            def git(*args):
                return subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.DEVNULL).decode().strip()

            git("init")
            git("config", "user.name", "Fixture")
            git("config", "user.email", "fixture@example.invalid")
            (repo / "old.txt").write_text("old\n")
            (repo / "deleted.txt").write_text("remove\n")
            git("add", ".")
            git("commit", "-m", "base")
            base = git("rev-parse", "HEAD")
            (repo / "old.txt").write_text("новое\n")
            (repo / "deleted.txt").unlink()
            (repo / "new.txt").write_text("untracked\n")
            binary = bytes(range(256))
            (repo / "binary.dat").write_bytes(binary)

            def remote(action, sandbox_id, python, flag, script, workdir, commit, **kwargs):
                self.assertEqual(action, "exec")
                return subprocess.run([python, flag, script.replace("/job/", str(job) + "/"), workdir, commit], **kwargs)

            with patch.object(driver, "sandbox", side_effect=remote):
                receipt = driver.export_patch("sandbox", {"working_dir": str(repo), "base_commit": base}, output)
            self.assertGreater(receipt["bytes"], 0)
            git("reset", "--hard", base)
            git("clean", "-fd")
            git("apply", str(output / "model.patch"))
            self.assertEqual((repo / "old.txt").read_text(), "новое\n")
            self.assertEqual((repo / "new.txt").read_text(), "untracked\n")
            self.assertEqual((repo / "binary.dat").read_bytes(), binary)
            self.assertFalse((repo / "deleted.txt").exists())

    def test_model_timeout_still_exports_patch_session_and_deletes_sandbox(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            instruction = root / "instruction.md"
            instruction.write_text("Implement the public issue.")
            task = {"instance_id": "repo-1", "image": "base@sha256:abc", "working_dir": "/repo",
                    "base_commit": "a" * 40, "archive_sha256": "b" * 64, "cpus": 1, "memory_mb": 4096}
            overlay = {"image": "local:latest", "image_id": "sha256:overlay"}
            args = Namespace(mode="live", model="gigachat", reasoning="on",
                             deadline=datetime.fromtimestamp(9000, timezone.utc))
            operations = []

            def sandbox(action, *values, **kwargs):
                operations.append((action, values))
                if action == "create":
                    return subprocess.CompletedProcess([], 0, "box\n", "")
                if action == "exec":
                    self.assertEqual(values[:2], ("--timeout-seconds", "3030"))
                    self.assertIn("3000s", values)
                    raise subprocess.TimeoutExpired("agent", 3000)
                return subprocess.CompletedProcess([], 0, "", "")

            with (patch.object(driver, "WORK", root / "work"),
                  patch.object(driver.time, "time", return_value=1000),
                  patch.object(driver, "public_instruction", return_value=(instruction.read_text(), instruction.read_text())),
                  patch.object(driver, "inspect_image", return_value={"Id": "sha256:overlay"}),
                  patch.object(driver, "check_model"), patch.object(driver, "private_services", nullcontext),
                  patch.object(driver, "sandbox", side_effect=sandbox), patch.object(driver, "verify_repository"),
                  patch.object(driver, "export_patch") as exported,
                  patch.object(driver, "export_session", return_value="saved") as session,
                  patch.object(driver, "score", return_value={name: None for name in driver.USAGE_FIELDS}),
                  patch.object(driver, "final_message", return_value=""), redirect_stdout(io.StringIO())):
                folder, result = driver.run_task(args, task, overlay, instruction)
            self.assertEqual(result["status"], "timeout")
            self.assertEqual(result["evaluation"], "pending")
            self.assertEqual(result["patch_export"], "saved")
            exported.assert_called_once()
            session.assert_called_once()
            self.assertEqual(operations[-1][0], "delete")
            self.assertEqual(json.loads((folder / "settings.json").read_text())["timeout_s"], 3000)

    def test_every_shell_reaches_launcher_and_preserves_result_identity(self):
        for agent in driver.AGENTS:
            with self.subTest(agent=agent), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                instruction = root / "instruction.md"
                instruction.write_text("Implement the public issue.")
                task = {"instance_id": "repo-1", "image": "base@sha256:abc", "working_dir": "/repo",
                        "base_commit": "a" * 40, "archive_sha256": "b" * 64, "cpus": 1, "memory_mb": 4096}
                overlay = {"image": "local:latest", "image_id": "sha256:overlay", "agents": list(driver.AGENTS)}
                args = Namespace(mode="live", model="gigachat", reasoning="on", agent=agent,
                                 deadline=datetime.fromtimestamp(9000, timezone.utc))
                operations = []

                def sandbox(action, *values, **kwargs):
                    operations.append((action, values))
                    return subprocess.CompletedProcess([], 0, "box\n" if action == "create" else "", "")

                with (patch.object(driver, "WORK", root / "work"),
                      patch.object(driver.time, "time", return_value=1000),
                      patch.object(driver, "public_instruction", return_value=(instruction.read_text(), instruction.read_text())),
                      patch.object(driver, "inspect_image", return_value={"Id": "sha256:overlay"}),
                      patch.object(driver, "check_model"), patch.object(driver, "private_services", nullcontext),
                      patch.object(driver, "sandbox", side_effect=sandbox), patch.object(driver, "verify_repository"),
                      patch.object(driver, "export_patch"), patch.object(driver, "export_session", return_value="saved"),
                      patch.object(driver, "score", return_value={name: None for name in driver.USAGE_FIELDS}),
                      patch.object(driver, "final_message", return_value="done") as final,
                      redirect_stdout(io.StringIO())):
                    folder, result = driver.run_task(args, task, overlay, instruction)

                command = next(values for action, values in operations if action == "exec")
                launch_index = command.index("/opt/run_agent.py")
                self.assertEqual(command[launch_index + 1], agent)
                self.assertIn("BI_MCP_ENABLED=0", command)
                self.assertIn("BI_WORKDIR=/repo", command)
                self.assertIn(f"-gigachat-{agent}-", folder.name)
                settings = json.loads((folder / "settings.json").read_text())
                self.assertEqual(settings["agent"], agent)
                self.assertTrue(settings["reasoning"])
                self.assertEqual(result["agent"], agent)
                self.assertEqual(result["repeat"], 1)
                self.assertTrue(result["reasoning"])
                self.assertEqual(result["status"], "finished")
                final.assert_called_once_with(folder, agent)
                self.assertEqual(operations[-1][0], "delete")


if __name__ == "__main__":
    unittest.main()
