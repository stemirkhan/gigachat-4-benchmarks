import gzip
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import Mock, patch
import http.client
import socket
from hosted_gateway import DirectCloudConnection

from hosted_gateway import (DEEPSEEK, GIGA, GatewayServer, CurlResponse, assistant_message, normalize, quota_blocked, quota_checkpoint,
                            summarize, usage_meters)
from gateway import TunnelConnection


def meters(rolling=0, weekly=0, monthly=0):
    return {name: {"status": "ok", "percent": value, "resetsAt": "2026-12-06T23:00:00Z"}
            for name, value in (("rolling", rolling), ("weekly", weekly), ("monthly", monthly))}


class HostedTests(unittest.TestCase):
    def test_cloud_admission_replays_only_unadmitted_identical_request(self):
        import io
        from urllib.error import HTTPError
        from hosted_gateway import cloud_completion
        client, server = Mock(), Mock()
        def rejection(payload, status=429):
            return HTTPError("https://example.invalid", status, "denied", {"Content-Type": "application/json",
                             "Retry-After": "42"}, io.BytesIO(json.dumps(payload).encode()))
        original = {"model": GIGA, "messages": [{"role": "user", "content": "unchanged"}]}
        ok = Mock(status=200)
        with tempfile.TemporaryDirectory() as name:
            path = Path(name)
            client.completion.side_effect = [rejection({"status": 429, "message": "Too Many Requests"}), ok]
            admissions = []
            reply, _ = cloud_completion(server, client, original, "session", path, "request", admissions)
            self.assertIs(reply, ok)
            self.assertEqual(admissions, [1])
            self.assertEqual(client.completion.call_args_list[0], client.completion.call_args_list[1])
            server.defer_cloud_requests.assert_called_once_with(42)
            entry = json.loads((path / "cloud-admission.jsonl").read_text())
            self.assertEqual((entry["request_id"], entry["status"], entry["delay_s"]), ("request", 429, 42))
            for status, data in ((403, {"status": 403}), (429, {"message": "error", "usage": {"total_tokens": 1}})):
                client.reset_mock()
                client.completion.side_effect = [rejection(data, status)]
                with cloud_completion(server, client, original, "session", path, "second", [])[0] as raw:
                    self.assertEqual(raw.status, status)
                    self.assertEqual(json.load(raw), data)
                client.completion.assert_called_once()

    def test_cloud_retries_connect_without_replaying_request(self):
        conn = DirectCloudConnection("example.invalid", timeout=1800)
        fake_socket = Mock()
        fake_socket.getpeername.return_value = ("192.0.2.1", 443)
        def reconnect(instance):
            if mocked.call_count == 1:
                raise socket.gaierror(socket.EAI_AGAIN, "temporary lookup failure")
            instance.sock = fake_socket
        with patch.object(http.client.HTTPSConnection, "connect", autospec=True, side_effect=reconnect) as mocked:
            with patch("hosted_gateway.time.sleep"):
                conn.request("POST", "/test", body=b"unique-payload")
        self.assertEqual(mocked.call_count, 2)
        self.assertEqual(sum(call.args[0] == b"unique-payload" for call in fake_socket.sendall.call_args_list), 1)
        fake_socket.settimeout.assert_called_with(1800)
        fake_socket.sendall.side_effect = ConnectionResetError("post-dispatch")
        with self.assertRaises(ConnectionResetError):
            conn.send(b"does not retry")
        conn.close()

    def test_dns_fallback_preserves_tls_hostname(self):
        conn = DirectCloudConnection("example.invalid", timeout=45)
        address = (conn.host, conn.port)
        with patch.object(conn, "peers", {address: (100, "192.0.2.1")}):
            with patch("hosted_gateway.time.monotonic", return_value=101), patch("socket.create_connection") as create:
                create.side_effect = [socket.gaierror(socket.EAI_NONAME, "DNS failed"), "connected"]
                self.assertEqual(conn.open_socket(address, 30, None), "connected")
                self.assertEqual(create.call_args.args[0], ("192.0.2.1", 443))
            self.assertEqual(conn.host, "example.invalid")
            with patch("hosted_gateway.time.monotonic", return_value=1001), patch("socket.create_connection") as create:
                create.side_effect = socket.gaierror(socket.EAI_NONAME, "DNS failed")
                with self.assertRaises(socket.gaierror):
                    conn.open_socket(address, 30, None)
                create.assert_called_once()

    def test_curl_response_preserves_stream_after_status_and_headers(self):
        from io import BytesIO
        process = Mock()
        process.stdout = BytesIO(b"HTTP/1.1 100 Continue\r\n\r\nHTTP/2 200\r\n"
                                 b"Content-Type: text/event-stream\r\nRetry-After: 10\r\n\r\n"
                                 b"data: {\"choices\":[]}\n\ndata: [DONE]\n\n")
        process.wait.return_value = 0
        process.poll.return_value = 0
        with CurlResponse(process) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers.get("Retry-After"), "10")
            self.assertEqual(response.readline(), b"data: {\"choices\":[]}\n")
            self.assertIn(b"[DONE]", response.read())
        self.assertTrue(process.stdout.closed)

    def test_normalization_pins_model_effort_and_preserves_tool_history(self):
        original = {"model": "someone-else", "max_tokens": 7, "reasoning_effort": "max",
                    "api_key": "not a body field",
                    "messages": [{"role": "developer", "content": "instructions"},
                                 {"role": "assistant", "reasoning": "past thought",
                                  "tool_calls": [{"id": "local"}]},
                                 {"role": "tool", "tool_call_id": "local", "content": "result"}],
                    "stream": True}
        for mode in (True, False):
            cloud = normalize(original, {"model": GIGA, "reasoning": mode})
            self.assertEqual(cloud["model"], GIGA)
            self.assertEqual(cloud["chat_template_kwargs"]["reasoning"], mode)
            self.assertNotIn("max_tokens", cloud)
            self.assertNotIn("api_key", cloud)
            go = normalize(original, {"model": DEEPSEEK, "reasoning": mode})
            self.assertEqual(go["reasoning_effort"], "high" if mode else "none")
            self.assertEqual(go["max_tokens"], 384000)
            self.assertEqual(go["messages"][0]["role"], "system")
            self.assertEqual(go["messages"][1]["reasoning_content"], "past thought")
            self.assertEqual(go["messages"][2]["tool_call_id"], "local")
            self.assertTrue(go["stream_options"]["include_usage"])
        self.assertEqual(original["messages"][0]["role"], "developer")

    def test_quota_uses_actual_allowance_without_early_reserve(self):
        self.assertEqual(quota_blocked(usage_meters({"usage": meters(20, 40, 60)})), [])
        self.assertEqual(quota_blocked(meters(95, 97, 98)), [])
        self.assertEqual(quota_blocked(meters(99, 99, 99)), [])
        quota = meters(100, 99, 100)
        quota["weekly"]["status"] = "rate-limited"
        self.assertEqual(quota_blocked(quota), ["rolling", "weekly", "monthly"])
        with self.assertRaises(ValueError):
            usage_meters({"usage": meters(101)})

    def test_quota_checkpoint_uses_latest_reset_of_blocked_windows(self):
        quota = meters(100, 100, 5)
        quota["rolling"]["resetsAt"] = "2026-12-06T23:59:59Z"
        quota["weekly"]["resetsAt"] = "2026-12-07T00:00:00Z"
        quota["monthly"]["resetsAt"] = "2026-12-25T00:00:00Z"
        checkpoint = quota_checkpoint(quota, "before_request", "id")
        self.assertEqual(checkpoint["blocked"], ["rolling", "weekly"])
        self.assertEqual(checkpoint["retry_at"], "2026-12-07T00:00:00+00:00")
        self.assertEqual(checkpoint["retry_at_epoch"], 1796601600)

    def test_stream_summary_detects_length_reasoning_and_usage(self):
        raw = b"".join(b"data: " + json.dumps(x).encode() + b"\n\n" for x in (
            {"model": DEEPSEEK, "choices": [{"index": 0, "delta": {"reasoning_content": "think"}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]},
            {"choices": [], "usage": {"prompt_tokens": 4, "completion_tokens": 5},
             "opencode": {"allowance": 0.001}},
        )) + b"data: [DONE]\n\n"
        result = summarize(raw, True)
        self.assertEqual(result["reasoning_chars"], 5)
        self.assertEqual(result["finish_reasons"], {"0": "length"})
        self.assertEqual(result["usage"]["completion_tokens"], 5)
        self.assertEqual(result["provider_allowance"], 0.001)

    def test_pilot_replays_complete_streamed_tool_call(self):
        chunks = [
            {"delta": {"reasoning_content": "prior "}},
            {"delta": {"reasoning_content": "thought"}},
            {"delta": {"tool_calls": [{"index": 0, "id": "call_demo", "function": {
                "name": "get_demo_ticket", "arguments": '{"ticket_id":'}}]}},
            {"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"T-41"}'}}]}},
            {"delta": {}, "finish_reason": "tool_calls"},
        ]
        raw = b"".join(b"data: " + json.dumps({"choices": [part]}).encode() + b"\n\n"
                       for part in chunks)
        message = assistant_message(raw, True)
        self.assertEqual(message["reasoning_content"], "prior thought")
        call = message["tool_calls"][0]
        self.assertEqual(call["id"], "call_demo")
        self.assertEqual(json.loads(call["function"]["arguments"]), {"ticket_id": "T-41"})

    def test_offline_unix_gateway_uses_scripted_response_and_keeps_raw_log(self):
        with tempfile.TemporaryDirectory() as name:
            work = Path(name)
            attempt = work / "attempts" / "probe"
            attempt.mkdir(parents=True)
            (attempt / "settings.json").write_text(json.dumps({
                "model": GIGA, "mode": "smoke", "agent": "pi",
                "reasoning": False, "case": "frontend"}))
            path = work / "gateway.sock"
            with GatewayServer(path, work, {}, offline=True) as server:
                worker = Thread(target=server.serve_forever)
                worker.start()
                try:
                    connection = TunnelConnection("localhost", timeout=4, path=path)
                    connection.request("POST", "/r/probe/v1/chat/completions", body=json.dumps({
                        "model": GIGA, "messages": [{"role": "user", "content": "test"}], "stream": True}),
                        headers={"Content-Type": "application/json"})
                    result = connection.getresponse()
                    self.assertEqual(result.status, 200)
                    data = result.read()
                    self.assertIn(b"data: [DONE]", data)
                    connection.close()
                finally:
                    server.shutdown()
                    worker.join()
            events = [json.loads(line) for line in (attempt / "model.jsonl").read_text().splitlines()]
            self.assertEqual(events[-1]["stage"], "frontend_smoke")
            self.assertEqual(events[-1]["usage"]["total_tokens"], 140)
            with gzip.open(attempt / "model.raw.jsonl.gz", "rt") as handle:
                raw = [json.loads(line) for line in handle]
            self.assertEqual(raw[0]["request"]["messages"][0]["content"], "test")
            self.assertIn("data: [DONE]", raw[-1]["raw"])

    def test_live_quota_guard_never_invokes_completion_at_checkpoint(self):
        with tempfile.TemporaryDirectory() as name:
            work = Path(name)
            attempt = work / "attempts" / "probe"
            attempt.mkdir(parents=True)
            (attempt / "settings.json").write_text(json.dumps({
                "model": DEEPSEEK, "mode": "live", "agent": "pi", "reasoning": True}))
            path = work / "gateway.sock"
            with GatewayServer(path, work, {}, offline=True) as server:
                client = Mock()
                client.usage.return_value = meters(rolling=100)
                server.clients[DEEPSEEK] = client
                worker = Thread(target=server.serve_forever)
                worker.start()
                try:
                    connection = TunnelConnection("localhost", timeout=4, path=path)
                    connection.request("POST", "/r/probe/v1/chat/completions",
                                       body=json.dumps({"messages": [{"role": "user", "content": "test"}]}),
                                       headers={"Content-Type": "application/json"})
                    result = connection.getresponse()
                    self.assertEqual(result.status, 429)
                    self.assertEqual(json.load(result)["error"]["code"], "go_quota_checkpoint")
                    connection.close()
                finally:
                    server.shutdown()
                    worker.join()
            client.completion.assert_not_called()
            self.assertTrue((attempt / "quota-checkpoint.json").exists())

    def test_go_http_errors_checkpoint_only_on_confirmed_allowance_exhaustion(self):
        cases = (("quota", 429, meters(100), True), ("ordinary_rate_limit", 429, meters(99), False),
                 ("meter_unavailable", 429, OSError("meter unavailable"), False),
                 ("insufficient_balance", 402, meters(100), True))
        for name, code, after, exhausted in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as name_tmp:
                work = Path(name_tmp)
                attempt = work / "attempts/probe"
                attempt.mkdir(parents=True)
                (attempt / "settings.json").write_text(json.dumps({
                    "model": DEEPSEEK, "mode": "live", "agent": "pi", "reasoning": True}))
                socket = work / "gateway.sock"
                with GatewayServer(socket, work, {}, offline=True) as server:
                    upstream = Mock(status=code, headers={"Content-Type": "application/json", "Retry-After": "15"})
                    raw = b'{"error":{"message":"provider request refused"}}'
                    upstream.read.return_value = raw
                    client = Mock()
                    client.usage.side_effect = [meters(99), after]
                    client.completion.return_value = upstream
                    server.clients[DEEPSEEK] = client
                    worker = Thread(target=server.serve_forever)
                    worker.start()
                    try:
                        connection = TunnelConnection("localhost", timeout=4, path=socket)
                        connection.request("POST", "/r/probe/v1/chat/completions",
                            body=json.dumps({"messages": [{"role": "user", "content": "test"}]}),
                            headers={"Content-Type": "application/json"})
                        result = connection.getresponse()
                        actual = result.read()
                        if exhausted:
                            self.assertEqual(result.status, 429)
                            self.assertEqual(json.loads(actual)["error"]["code"], "go_quota_checkpoint")
                        else:
                            self.assertEqual(result.status, code)
                            self.assertEqual(actual, raw)
                            self.assertEqual(result.getheader("Retry-After"), "15")
                        connection.close()
                    finally:
                        server.shutdown()
                        worker.join()
                client.completion.assert_called_once()
                self.assertEqual(client.usage.call_count, 2)
                marker = attempt / "quota-checkpoint.json"
                self.assertEqual(marker.is_file(), exhausted)
                summary = json.loads((attempt / "model.jsonl").read_text().splitlines()[-1])
                self.assertEqual(summary["status"], code)
                if exhausted:
                    saved = json.loads(marker.read_text())
                    self.assertEqual(saved["phase"], f"after_http_{code}")
                    self.assertEqual(saved["blocked"], ["rolling"])
                    self.assertIsNotNone(saved["retry_at_epoch"])
                else:
                    self.assertNotEqual(summary["stage"], "go_quota_checkpoint")


if __name__ == "__main__":
    unittest.main()
