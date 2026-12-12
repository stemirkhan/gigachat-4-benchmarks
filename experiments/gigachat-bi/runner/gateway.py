"""Serve one measured model endpoint per attempt on the private agent network."""

import http.client
import json
import os
import re
import socket
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import calibration

WORK = Path(os.environ.get("BI_WORK", "/runtime"))
ATTEMPT_ROUTE = re.compile(r"/r/([a-z0-9-]{1,80})/v1/(models|chat/completions)")


class TunnelConnection(http.client.HTTPConnection):
    def __init__(self, host, *, timeout, path=None):
        super().__init__(host, timeout=timeout)
        self.path = path or WORK / "upstream" / "llama.sock"

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(self.path))


def upstream():
    return TunnelConnection("localhost", timeout=720)


def save_event(directory, event):
    line = (json.dumps(event, ensure_ascii=False) + "\n").encode()
    fd = os.open(directory / "model.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "ab", buffering=0) as output:
        output.write(line)


def normalize(body, attempt):
    body["model"] = attempt["model"]
    # Clients can supply any of llama-server's three aliases, including SDK defaults.
    for field in ("max_tokens", "max_completion_tokens", "n_predict"):
        body.pop(field, None)
    body.pop("reasoning_effort", None)
    body.pop("thinking", None)
    body.update(temperature=0.6, top_p=0.95, top_k=20,
                min_p=0.0, presence_penalty=0.0, repeat_penalty=1.0)
    if body.get("stream"):
        body["stream_options"] = {"include_usage": True}
    option = "reasoning" if attempt["model"] == "gigachat" else "enable_thinking"
    body["chat_template_kwargs"] = {option: attempt.get("reasoning", True)}
    # The Qwen template accepts a leading system message rather than developer.
    if attempt["model"] == "qwen":
        for message in body["messages"]:
            if message["role"] == "developer":
                message["role"] = "system"
    return body


def repeated_instance_lookup(messages):
    """Four consecutive identical lookups of the static Superset instance metadata."""
    rounds = 0
    signature = None
    for message in reversed(messages):
        if message.get("role") == "tool":
            continue
        if message.get("role") != "assistant" or not message.get("tool_calls"):
            break
        for call in message["tool_calls"]:
            function = call.get("function", {})
            name = function.get("name", "")
            if "superset" not in name or not name.endswith("__get_instance_info"):
                return False
            try:
                args = json.loads(function.get("arguments", "{}"))
            except (ValueError, TypeError):
                return False
            if signature is None:
                signature = (name, args)
            if signature != (name, args):
                return False
        rounds += 1
        if rounds == 4:
            return True
    return False


RECONCILE_SQL = """SELECT to_char(posted_on, 'YYYY-MM') AS period,
       sum(CASE WHEN operation = 'refund' THEN -amount_rub ELSE amount_rub END) AS net_rub
FROM public.payments WHERE status = 'posted'
GROUP BY 1 ORDER BY 1"""
EVIDENCE_SQL = """SELECT p.payment_id, p.amount_rub
FROM public.payments p JOIN public.orders o USING (order_id)
WHERE p.status = 'posted' AND date_trunc('month', p.posted_on) <> date_trunc('month', o.created_on)
ORDER BY p.payment_id"""


def mock_turn(body, nonce=None, case=None):
    """Follow the actual MCP route and fail smoke if Superset data is absent."""
    messages = body.get("messages", [])
    tools = {item["function"]["name"]: item["function"].get("description", "")
             for item in body.get("tools", []) if "function" in item}
    call_tool = next((name for name in tools if name.endswith("call_tool")), None)
    search_tools = next((name for name in tools if name.endswith("search_tools")), None)
    if call_tool is None and "Code Mode" in tools.get("execute", ""):
        call_tool = "execute"
    if call_tool is None and "mcp__superset__call_tool" in tools.get("tool_search", ""):
        call_tool = "tool_call"
    if call_tool is None:
        if search_tools is not None:
            return "", search_tools, {"query": "call_tool"}, "discovery"
        detail = "missing_mcp" if tools else "auxiliary"
        return "Сверка платежей", None, None, detail

    prior_calls = [call for message in messages for call in message.get("tool_calls", [])
                   if call.get("function", {}).get("name") == call_tool]
    index = len(prior_calls)
    results = json.dumps([message.get("content") for message in messages
                          if message.get("role") == "tool"], ensure_ascii=False)
    stages = [
        ("list_dashboards", {}, "payments-overview"),
        ("get_chart_data", {"identifier": 1}, "82000"),
        ("get_dataset_info", {"identifier": 3}, "o.created_on"),
        ("execute_sql", {"database_id": 1, "sql": RECONCILE_SQL}, "98000"),
        ("execute_sql", {"database_id": 1, "sql": EVIDENCE_SQL}, "PM-8571"),
    ]
    if nonce:
        stages = [("execute_sql", {"database_id": 1, "sql": calibration.sql(nonce)},
                   calibration.expected(nonce))]
    elif case:
        fixture = case["fixture"]
        stages = [
            ("list_dashboards", {}, "payments-overview"),
            ("get_chart_data", {"identifier": fixture["chart_id"]}, "net_rub"),
            ("get_dataset_info", {"identifier": fixture["dataset_ids"]["monthly_payments"]}, "SELECT"),
            ("execute_sql", {"database_id": fixture["database_id"],
                             "sql": "SELECT COUNT(*) AS probe_payment_count FROM public.payments"}, "probe_payment_count"),
        ]
    if index and not all(marker in results for _, _, marker in stages[:index]):
        return "Проверка MCP не получила ожидаемые данные.", None, None, "bad_mcp_result"
    if index < len(stages):
        name, request, _ = stages[index]
        arguments = {"name": name, "arguments": {"request": request}}
        if call_tool == "execute":
            arguments = {"code": f"return await tools.superset.call_tool({json.dumps(arguments)});"}
        elif call_tool == "tool_call":
            arguments = {"calls": [{"name": "mcp__superset__call_tool", "arguments": arguments}]}
        return "", call_tool, arguments, name
    if nonce:
        return calibration.expected(nonce), None, None, "verified_calibration"
    if case:
        return json.dumps({**case["expected"], "explanation": "Контроль передачи ответа через CLI и MCP."},
                          ensure_ascii=False), None, None, "verified_mcp"
    answer = {
        "actual_october_rub": 100000, "actual_november_rub": 98000,
        "actual_change_pct": -2, "excluded_total_rub": 16000,
        "excluded_payment_ids": ["PM-8532", "PM-8557", "PM-8571"],
        "explanation": ("Отчёт сравнивает месяцы оформления заказа и проведения платежа. "
                        "Три платежа ноября относятся к заказам октября и выпали из отчёта."),
    }
    return json.dumps(answer, ensure_ascii=False), None, None, "verified_mcp"


def mock_shell_turn(body, agent, marker):
    if not re.fullmatch(r"[a-f0-9]{32}", marker):
        raise ValueError("Invalid local tool probe")
    tool = {"pi": "bash", "opencode": "shell", "dsh": "bash", "hermes": "terminal", "goose": "shell"}[agent]
    has_tool = any(item.get("function", {}).get("name") == tool for item in body.get("tools", []))
    if not has_tool:
        return "Проверка среды", None, None, "auxiliary"
    if any(m.get("role") == "tool" and marker in str(m.get("content")) for m in body["messages"]):
        return marker, None, None, "tool_probe_done"
    if any(m.get("role") == "tool" for m in body["messages"]):
        return "Tool probe failed", None, None, "tool_probe_error"
    args = {"command": f"printf %s {marker} > /job/.tool-probe && cat /job/.tool-probe"}
    if agent == "dsh":
        args["description"] = "Create and read a verification marker"
    return "", tool, args, "tool_probe_requested"


def mock_reply(body, nonce=None, case=None, *, frontend=False, shell_probe=None):
    if shell_probe:
        content, tool, arguments, stage = mock_shell_turn(body, *shell_probe)
    elif frontend:
        content, tool, arguments, stage = "Проверка окружения завершена.", None, None, "frontend_smoke"
    else:
        content, tool, arguments, stage = mock_turn(body, nonce, case)
    message = {"role": "assistant"}
    finish = "stop"
    if tool:
        finish = "tool_calls"
        message["tool_calls"] = [{
            "id": "call_" + uuid.uuid4().hex[:16], "type": "function",
            "function": {"name": tool, "arguments": json.dumps(arguments, ensure_ascii=False)},
        }]
    else:
        message["content"] = content
    result = {
        "id": "chatcmpl-" + uuid.uuid4().hex, "created": int(time.time()),
        "model": body["model"],
    }
    usage = {"prompt_tokens": 123, "completion_tokens": 17, "total_tokens": 140,
             "prompt_tokens_details": {"cached_tokens": 32}}
    if not body.get("stream"):
        data = {**result, "object": "chat.completion", "usage": usage,
                "choices": [{"index": 0, "message": message, "finish_reason": finish}]}
        return "application/json", [json.dumps(data).encode()], stage

    chunk = {**result, "object": "chat.completion.chunk"}
    if tool:
        message["tool_calls"][0]["index"] = 0
    events = [
        {**chunk, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]},
        {**chunk, "choices": [{"index": 0, "delta": message, "finish_reason": None}]},
        {**chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
        {**chunk, "choices": [], "usage": usage},
    ]
    chunks = [f"data: {json.dumps(event)}\n\n".encode() for event in events]
    chunks.append(b"data: [DONE]\n\n")
    return "text/event-stream", chunks, stage


def summarize_response(raw, stream):
    if stream:
        events = []
        for line in raw.splitlines():
            if line.startswith(b"data:") and line[5:].strip() not in (b"[DONE]", b""):
                try:
                    events.append(json.loads(line[5:]))
                except ValueError:
                    continue
    else:
        try:
            events = [json.loads(raw)]
        except ValueError:
            events = []
    usage, fragments = None, []
    for event in events:
        if event.get("usage") is not None:
            usage = event["usage"]
        for choice in event.get("choices", []):
            data = choice.get("delta", choice.get("message", {}))
            if isinstance(data.get("content"), str):
                fragments.append(data["content"])
    return usage, "".join(fragments)


class Gateway(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def write_json(self, value, status=200):
        data = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def attempt(self):
        match = ATTEMPT_ROUTE.fullmatch(urlsplit(self.path).path)
        if match is None:
            return None
        directory = WORK / "attempts" / match[1]
        try:
            metadata = json.loads((directory / "settings.json").read_text())
        except FileNotFoundError:
            return None
        if time.time() >= metadata["deadline"]:
            return None
        return directory, match[2], metadata

    def do_GET(self):
        if self.path == "/health":
            return self.write_json({"ready": True})
        attempt = self.attempt()
        if not attempt or attempt[1] != "models":
            return self.write_json({"error": "Unknown endpoint or expired attempt"}, 404)
        return self.write_json({"object": "list", "data": [{"id": attempt[2]["model"], "object": "model"}]})

    def do_POST(self):
        attempt = self.attempt()
        if not attempt or attempt[1] != "chat/completions":
            return self.write_json({"error": "Unknown endpoint or expired attempt"}, 404)
        directory, _, metadata = attempt
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 16 * 1024 * 1024:
                return self.write_json({"error": "Invalid request size"}, 400)
            original = json.loads(self.rfile.read(size))
            body = normalize(original, metadata)
        except (KeyError, TypeError, ValueError):
            return self.write_json({"error": "Invalid Chat Completions request"}, 400)

        if metadata.get("protocol") == 2 and metadata.get("case") == "bi":
            halt = directory / "halt.json"
            if halt.exists() or repeated_instance_lookup(body["messages"]):
                if not halt.exists():
                    halt.write_text(json.dumps({"reason": "repeated_instance_lookup", "time": time.time()}))
                return self.write_json({"error": {"message": "Repeated identical Superset instance lookup",
                                                  "type": "invalid_request_error", "code": "metadata_loop"}}, 400)

        request_id = uuid.uuid4().hex
        start = time.monotonic()
        save_event(directory, {"id": request_id, "event": "start", "time": time.time(),
                               "tools": len(body.get("tools", [])), "request": body})
        connection = None
        captured = bytearray()
        stage, latency, error, status = None, None, None, 502
        sent = False
        try:
            if metadata["mode"] == "smoke":
                media, chunks, stage = mock_reply(body, metadata.get("calibration_nonce"),
                                                 metadata if metadata.get("expected") else None,
                                                 frontend=metadata.get("case") in {"frontend", "ticket_history", "swe-rebench"},
                                                 shell_probe=(metadata["agent"], metadata["tool_probe"])
                                                 if metadata.get("tool_probe") else None)
                status = 200
            else:
                connection = upstream()
                connection.request("POST", "/v1/chat/completions", body=json.dumps(body).encode(),
                                   headers={"Content-Type": "application/json"})
                reply = connection.getresponse()
                status, media = reply.status, reply.getheader("Content-Type", "application/json")
                chunks = iter(reply.readline, b"") if "text/event-stream" in media else [reply.read()]
            self.send_response(status)
            self.send_header("Content-Type", media)
            self.end_headers()
            sent = True
            for chunk in chunks:
                if latency is None and chunk.strip():
                    latency = time.monotonic() - start
                captured.extend(chunk)
                self.wfile.write(chunk)
                self.wfile.flush()
        except (OSError, http.client.HTTPException, ValueError) as exc:
            error = type(exc).__name__
            if not sent:
                self.write_json({"error": "Model transport failed"}, status)
        finally:
            if connection is not None:
                connection.close()
            usage, content = summarize_response(captured, body.get("stream"))
            save_event(directory, {"id": request_id, "event": "finish", "status": status,
                                   "elapsed_s": round(time.monotonic() - start, 4),
                                   "first_response_s": latency, "usage": usage, "error": error,
                                   "stage": stage, "content": content,
                                   "raw": captured.decode("utf-8", errors="replace")})


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Gateway).serve_forever()
