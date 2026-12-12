import importlib.util
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


MODULE = Path(os.environ["DEVELOPMENT_PROJECT"]) / "api/server.py"
spec = importlib.util.spec_from_file_location("development_tickets_api", MODULE)
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)


class TicketsAPITests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.database = self.root / "tickets.sqlite3"
        self.static = self.root / "dist"
        self.static.mkdir()
        self.start_server()

    def start_server(self):
        self.server = api.TicketsServer(("127.0.0.1", 0), self.database, self.static)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def stop_server(self):
        self.server.shutdown()
        self.thread.join(timeout=3)
        self.server.server_close()

    def tearDown(self):
        self.stop_server()
        self.temporary.cleanup()

    def request(self, path, body=None, *, raw=None, content_type="application/json"):
        payload = json.dumps(body).encode() if body is not None else raw
        headers = {"Content-Type": content_type} if payload is not None else {}
        request = Request(self.base + path, data=payload, headers=headers,
                          method="PATCH" if payload is not None else "GET")
        try:
            response = urlopen(request, timeout=3)
        except HTTPError as error:
            response = error
        with response:
            data = response.read()
            value = json.loads(data) if response.headers.get_content_type() == "application/json" else data
            return response.status, value

    def test_seed_and_metadata_are_available_over_http(self):
        status, body = self.request("/api/tickets")
        self.assertEqual(status, 200)
        tickets = body["tickets"]
        self.assertEqual(len(tickets), 18)
        self.assertEqual([row["id"] for row in tickets], list(range(1, 19)))
        self.assertEqual(set(tickets[0]), {"id", "title", "description", "status", "assignee_id",
                                           "created_at", "updated_at"})
        self.assertEqual({row["status"] for row in tickets}, {"open", "in_progress", "done"})
        self.assertTrue(any(row["assignee_id"] is None for row in tickets))
        self.assertEqual(self.request("/api/users")[1]["users"], api.USERS)
        self.assertEqual(self.request("/api/statuses")[1]["statuses"], api.STATUSES)

    def test_filters_combine_and_cyrillic_search_is_case_insensitive(self):
        _, all_tickets = self.request("/api/tickets")
        query = urlencode({"search": "ОТЧЁТ", "status": "open", "assignee_id": 1})
        status, filtered = self.request("/api/tickets?" + query)
        expected = [ticket for ticket in all_tickets["tickets"]
                    if "отчёт" in (ticket["title"] + ticket["description"]).casefold()
                    and ticket["status"] == "open" and ticket["assignee_id"] == 1]
        self.assertEqual(status, 200)
        self.assertGreater(len(expected), 0)
        self.assertEqual(filtered["tickets"], expected)
        unassigned = self.request("/api/tickets?assignee_id=unassigned")[1]["tickets"]
        self.assertGreater(len(unassigned), 0)
        self.assertTrue(all(row["assignee_id"] is None for row in unassigned))
        absent = urlencode({"search": "несуществующая-строка"})
        self.assertEqual(self.request("/api/tickets?" + absent)[1], {"tickets": []})

    def test_patch_changes_only_requested_fields_and_persists_on_restart(self):
        _, original = self.request("/api/tickets/1")
        status, changed = self.request("/api/tickets/1", {"status": "in_progress", "assignee_id": 2})
        self.assertEqual(status, 200)
        value = changed["ticket"]
        self.assertEqual(value["status"], "in_progress")
        self.assertEqual(value["assignee_id"], 2)
        self.assertNotEqual(value["updated_at"], original["ticket"]["updated_at"])
        for field in ("id", "title", "description", "created_at"):
            self.assertEqual(value[field], original["ticket"][field])
        self.stop_server()
        self.start_server()
        self.assertEqual(self.request("/api/tickets/1")[1], changed)
        self.assertEqual(len(self.request("/api/tickets")[1]["tickets"]), 18)

    def test_unassign_preserves_status(self):
        before = self.request("/api/tickets/2")[1]["ticket"]
        status, changed = self.request("/api/tickets/2", {"assignee_id": None})
        self.assertEqual(status, 200)
        self.assertIsNone(changed["ticket"]["assignee_id"])
        self.assertEqual(changed["ticket"]["status"], before["status"])

    def test_bad_patch_cannot_partly_write_valid_fields(self):
        before = self.request("/api/tickets/1")[1]
        bad_updates = [{"status": "done", "assignee_id": 999}, {"status": "unknown"},
                       {"assignee_id": True}, {"assignee_id": "2"}, {"assignee_id": 0},
                       {"title": "rewrite"}, {}, ["invalid"]]
        for update in bad_updates:
            with self.subTest(update=update):
                status, error = self.request("/api/tickets/1", update)
                self.assertEqual(status, 422)
                self.assertEqual(set(error), {"error"})
                self.assertEqual(set(error["error"]), {"code", "message"})
                self.assertEqual(self.request("/api/tickets/1")[1], before)

    def test_error_contract_and_missing_ticket(self):
        for path in ("/api/tickets/999", "/api/tickets/no-id", "/api/missing"):
            self.assertEqual(self.request(path)[0], 404)
        self.assertEqual(self.request("/api/tickets/999", {"status": "done"})[0], 404)
        self.assertEqual(self.request("/api/tickets/1", raw=b"broken")[0], 400)
        self.assertEqual(self.request("/api/tickets/1", raw=b"{}", content_type="text/plain")[0], 415)
        for query in ("status=unknown", "assignee_id=-1", "status=open&status=done", "page=2"):
            self.assertEqual(self.request("/api/tickets?" + query)[0], 400)

    def test_optional_static_directory_shares_origin_without_shadowing_api(self):
        (self.static / "index.html").write_text("<h1>Frontend fixture</h1>")
        (self.static / "main.js").write_text("console.log('fixture');")
        self.assertEqual(self.request("/")[1], b"<h1>Frontend fixture</h1>")
        self.assertEqual(self.request("/main.js")[0], 200)
        self.assertEqual(self.request("/api/users")[1]["users"], api.USERS)
        (self.root / "secret.txt").write_text("outside")
        (self.static / "secret.txt").symlink_to(self.root / "secret.txt")
        self.assertEqual(self.request("/secret.txt")[0], 404)
        self.assertEqual(self.request("/%2e%2e/secret.txt")[0], 404)


if __name__ == "__main__":
    unittest.main()
