"""Evaluator-owned HTTP acceptance checks for the ticket history feature."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import select
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen


PROJECT = None
EVENT_FIELDS = {"id", "ticket_id", "actor_id", "field", "old_value", "new_value", "changed_at"}


class TicketHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.database = self.root / "tickets.sqlite3"
        self.process = None
        self.addCleanup(self.stop)
        self.start()

    def start(self):
        self.log = (self.root / "server.log").open("ab")
        self.process = subprocess.Popen(
            [sys.executable, str(PROJECT / "api/server.py"), "--host", "127.0.0.1",
             "--port", "0", "--db", str(self.database)],
            cwd=PROJECT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=self.log,
        )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError("The service exited before announcing its HTTP address")
            readable, _, _ = select.select([self.process.stdout], [], [], 0.2)
            if not readable:
                continue
            line = self.process.stdout.readline()
            try:
                address = json.loads(line)
            except ValueError:
                continue
            if isinstance(address, dict) and type(address.get("port")) is int:
                self.base = f"http://127.0.0.1:{address['port']}"
                self.assertEqual(self.request("/api/users")[0], 200)
                return
        raise TimeoutError("The service did not announce its HTTP address")

    def stop(self):
        if self.process is not None:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=5)
            self.process.stdout.close()
            self.process = None
        if getattr(self, "log", None) is not None:
            self.log.close()

    def request(self, path, body=None, *, actor=None, raw=None, content_type="application/json"):
        payload = json.dumps(body).encode() if body is not None else raw
        headers = {"Content-Type": content_type} if payload is not None else {}
        if actor is not None:
            headers["X-Actor-ID"] = str(actor)
        request = Request(self.base + path, data=payload, headers=headers,
                          method="PATCH" if payload is not None else "GET")
        try:
            response = urlopen(request, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            return response.status, json.load(response)

    def history(self, ticket_id):
        status, value = self.request(f"/api/tickets/{ticket_id}/history")
        self.assertEqual(status, 200)
        self.assertEqual(set(value), {"history"})
        events = value["history"]
        self.assertIsInstance(events, list)
        ids = []
        for event in events:
            self.assertEqual(set(event), EVENT_FIELDS)
            self.assertIs(type(event["id"]), int)
            self.assertGreater(event["id"], 0)
            self.assertIs(type(event["ticket_id"]), int)
            self.assertEqual(event["ticket_id"], ticket_id)
            self.assertIn(event["field"], {"status", "assignee_id"})
            self.assertIsInstance(event["changed_at"], str)
            self.assertTrue(event["changed_at"].endswith("Z"))
            timestamp = datetime.fromisoformat(event["changed_at"].replace("Z", "+00:00"))
            self.assertEqual(timestamp.utcoffset(), timezone.utc.utcoffset(timestamp))
            ids.append(event["id"])
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(len(ids), len(set(ids)))
        return events

    def assert_change(self, event, *, field, old, new, actor):
        self.assertEqual(event["field"], field)
        self.assertEqual(event["old_value"], old)
        self.assertEqual(event["new_value"], new)
        self.assertEqual(event["actor_id"], actor)
        self.assertIs(type(event["old_value"]), type(old))
        self.assertIs(type(event["new_value"]), type(new))
        self.assertIs(type(event["actor_id"]), type(actor))

    def test_new_service_has_empty_histories_and_unknown_ticket_is_404(self):
        self.assertEqual(self.history(1), [])
        self.assertEqual(self.history(18), [])
        status, error = self.request("/api/tickets/999/history")
        self.assertEqual(status, 404)
        self.assertEqual(error["error"]["code"], "not_found")

    def test_status_change_has_actor_old_and_new_value(self):
        before = self.request("/api/tickets/1")[1]["ticket"]
        began = datetime.now(timezone.utc).replace(microsecond=0)
        status, response = self.request("/api/tickets/1", {"status": "in_progress"}, actor=2)
        ended = datetime.now(timezone.utc)
        self.assertEqual(status, 200)
        self.assertEqual(set(response), {"ticket"})
        self.assertEqual(response["ticket"]["status"], "in_progress")
        events = self.history(1)
        self.assertEqual(len(events), 1)
        self.assert_change(events[0], field="status", old=before["status"], new="in_progress", actor=2)
        changed_at = datetime.fromisoformat(events[0]["changed_at"].replace("Z", "+00:00"))
        self.assertGreaterEqual(changed_at, began)
        self.assertLessEqual(changed_at, ended)

    def test_two_field_change_has_documented_order_and_unique_global_ids(self):
        self.assertEqual(self.request("/api/tickets/1", {"status": "done", "assignee_id": 3}, actor=1)[0], 200)
        events = self.history(1)
        self.assertEqual(len(events), 2)
        self.assert_change(events[0], field="status", old="open", new="done", actor=1)
        self.assert_change(events[1], field="assignee_id", old=1, new=3, actor=1)
        self.assertEqual(self.request("/api/tickets/2", {"status": "done"}, actor=3)[0], 200)
        other = self.history(2)
        self.assertEqual(len(other), 1)
        self.assertNotIn(other[0]["id"], {event["id"] for event in events})

    def test_unassign_reassign_and_legacy_actor_have_typed_values(self):
        self.assertEqual(self.request("/api/tickets/1", {"assignee_id": None})[0], 200)
        self.assertEqual(self.request("/api/tickets/1", {"assignee_id": 2}, actor=3)[0], 200)
        events = self.history(1)
        self.assertEqual(len(events), 2)
        self.assert_change(events[0], field="assignee_id", old=1, new=None, actor=None)
        self.assert_change(events[1], field="assignee_id", old=None, new=2, actor=3)

    def test_noop_does_not_record_events(self):
        self.assertEqual(self.request("/api/tickets/1", {"status": "done"}, actor=1)[0], 200)
        before = self.history(1)
        for patch in ({"status": "done"}, {"assignee_id": 1}, {"status": "done", "assignee_id": 1}):
            with self.subTest(patch=patch):
                self.assertEqual(self.request("/api/tickets/1", patch, actor=2)[0], 200)
                self.assertEqual(self.history(1), before)

    def test_invalid_actor_does_not_change_ticket_or_history(self):
        before = self.request("/api/tickets/1")[1]
        for actor in ("", "bad", "1.5", "0", "-1", "999"):
            with self.subTest(actor=actor):
                status, error = self.request("/api/tickets/1", {"status": "done"}, actor=actor)
                self.assertEqual(status, 422)
                self.assertEqual(error["error"]["code"], "invalid_actor")
                self.assertEqual(self.request("/api/tickets/1")[1], before)
                self.assertEqual(self.history(1), [])

    def test_failed_patch_is_atomic_and_does_not_add_history(self):
        self.assertEqual(self.request("/api/tickets/1", {"status": "in_progress"}, actor=2)[0], 200)
        before = self.request("/api/tickets/1")[1]
        events = self.history(1)
        for patch in ({"status": "done", "assignee_id": 999}, {"status": "unknown"},
                      {"assignee_id": True}, {"title": "rewrite"}, {}):
            with self.subTest(patch=patch):
                self.assertEqual(self.request("/api/tickets/1", patch, actor=1)[0], 422)
                self.assertEqual(self.request("/api/tickets/1")[1], before)
                self.assertEqual(self.history(1), events)
        self.assertEqual(self.request("/api/tickets/1", raw=b"broken", actor=1)[0], 400)
        self.assertEqual(self.history(1), events)
        self.assertEqual(self.request("/api/tickets/999", {"status": "done"}, actor=1)[0], 404)

    def test_restart_preserves_history_and_current_ticket(self):
        self.assertEqual(self.request("/api/tickets/1", {"status": "done", "assignee_id": 3}, actor=2)[0], 200)
        events = self.history(1)
        ticket = self.request("/api/tickets/1")[1]
        self.stop()
        self.start()
        self.assertEqual(self.history(1), events)
        self.assertEqual(self.request("/api/tickets/1")[1], ticket)
        self.assertEqual(self.request("/api/tickets/1", {"assignee_id": None}, actor=1)[0], 200)
        history = self.history(1)
        self.assertEqual(history[:-1], events)
        self.assertGreater(history[-1]["id"], events[-1]["id"])

    def test_old_schema_is_upgraded_without_losing_existing_ticket(self):
        self.stop()
        self.database.unlink()
        with sqlite3.connect(self.database) as database:
            database.executescript("""
                CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
                CREATE TABLE tickets (
                    id INTEGER PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('open', 'in_progress', 'done')),
                    assignee_id INTEGER REFERENCES users(id), created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                INSERT INTO users VALUES (2, 'Борис Соколов');
                INSERT INTO tickets VALUES (
                    55, 'Старая заявка', 'Создана прежней версией', 'in_progress', 2,
                    '2025-01-01T09:00:00Z', '2025-02-01T10:00:00Z'
                );
            """)
        self.start()
        status, value = self.request("/api/tickets/55")
        self.assertEqual(status, 200)
        self.assertEqual(value["ticket"]["title"], "Старая заявка")
        self.assertEqual(self.history(55), [])
        self.assertEqual(self.request("/api/tickets/55", {"status": "done"}, actor=3)[0], 200)
        history = self.history(55)
        self.assertEqual(len(history), 1)
        self.assert_change(history[0], field="status", old="in_progress", new="done", actor=3)


def main():
    global PROJECT
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    PROJECT = args.project.resolve()
    if not (PROJECT / "api/server.py").is_file():
        parser.error("The project must contain api/server.py")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    regression_log = args.output.with_suffix(".regression.log")
    environment = dict(os.environ, DEVELOPMENT_PROJECT=str(PROJECT))
    with regression_log.open("wb") as log:
        regression = subprocess.run(
            [sys.executable, str(Path(__file__).with_name("baseline_api.py")), "-v"],
            cwd=PROJECT, env=environment, stdout=log, stderr=subprocess.STDOUT, timeout=90,
        )
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TicketHistoryTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    receipt = {"case": "ticket_history", "tests_run": result.testsRun,
               "failures": [test.id() for test, _ in result.failures],
               "errors": [test.id() for test, _ in result.errors],
               "regression_passed": regression.returncode == 0,
               "regression_log": regression_log.name,
               "history_passed": result.wasSuccessful(),
               "passed": result.wasSuccessful() and regression.returncode == 0}
    args.output.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n")
    return int(not receipt["passed"])


if __name__ == "__main__":
    sys.exit(main())
