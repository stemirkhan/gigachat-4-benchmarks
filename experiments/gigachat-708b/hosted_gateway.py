"""Host-only inference relay for the two pinned, hosted model routes.

The isolated CLI receives a local endpoint and a dummy key. Only this process
reads real credentials and contacts the providers.
"""

import argparse
import errno
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import gzip
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import re
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
from threading import BoundedSemaphore, Lock
import time
from urllib import error, request
from urllib.parse import urlsplit
import uuid


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gigachat-bi/runner"))
from gateway import Gateway, mock_reply, save_event


GIGA = "GigaChat/GigaChat-4-708B-A41"
DEEPSEEK = "deepseek-v4.1-flash"
ROUTE = re.compile(r"/r/([a-z0-9-]{1,80})/v1/(models|chat/completions)")
RAW_LOCK = Lock()


@dataclass(frozen=True)
class Provider:
    name: str
    catalog_url: str
    chat_url: str
    context: int
    output: int | None


PROVIDERS = {
    GIGA: Provider("cloud", "https://foundation-models.api.cloud.ru/v1/models",
                   "https://foundation-models.api.cloud.ru/v1/chat/completions", 1_000_000, None),
    DEEPSEEK: Provider("go", "https://opencode.ai/inference/go/v1/models",
                       "https://opencode.ai/inference/go/openai/v1/chat/completions", 1_000_000, 384_000),
}
GO_USAGE = "https://opencode.ai/inference/go/v1/usage"


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class DirectCloudConnection(http.client.HTTPSConnection):
    """Retry temporary DNS/TCP failures only while no HTTP request has been sent."""
    peers = {}
    peers_lock = Lock()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = self.open_socket

    def open_socket(self, address, timeout, source_address):
        try:
            return socket.create_connection(address, timeout, source_address)
        except socket.gaierror:
            with self.peers_lock:
                cached = self.peers.get(address)
            if cached is None or time.monotonic() - cached[0] > 900:
                raise
            print("Cloud DNS lookup failed; reconnecting to a recently TLS-verified peer",
                  file=sys.stderr, flush=True)
            return socket.create_connection((cached[1], address[1]), timeout, source_address)

    def connect(self):
        read_timeout = self.timeout
        self.timeout = min(30, read_timeout)
        try:
            for attempt in range(3):
                try:
                    super().connect()
                except OSError as exc:
                    if self.sock is not None:
                        self.sock.close()
                        self.sock = None
                    temporary = isinstance(exc, TimeoutError) or exc.errno in (
                        socket.EAI_AGAIN, socket.EAI_NONAME, errno.ECONNRESET, errno.ECONNREFUSED, errno.ETIMEDOUT,
                        errno.EHOSTUNREACH, errno.ENETUNREACH,
                    )
                    if not temporary or attempt == 2:
                        raise
                    print(f"Cloud preconnect retry {attempt + 1}: {type(exc).__name__} errno={exc.errno}",
                          file=sys.stderr, flush=True)
                    time.sleep(2 ** attempt)
                else:
                    with self.peers_lock:
                        self.peers[(self.host, self.port)] = (time.monotonic(), self.sock.getpeername()[0])
                    self.sock.settimeout(read_timeout)
                    return
        finally:
            self.timeout = read_timeout


class DirectCloudHandler(request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(DirectCloudConnection, req, context=self._context)


class CurlResponse:
    """An HTTP response read incrementally from the official curl client."""
    def __init__(self, process):
        self.process = process
        self.body = process.stdout
        self.closed = False
        while True:
            line = self.body.readline()
            match = re.fullmatch(rb"HTTP/\S+ (\d{3})(?: ([^\r\n]*))?\r?\n", line)
            if not match:
                raise OSError("curl did not return an HTTP status line")
            self.status = int(match[1])
            self.reason = (match[2] or b"").decode("ascii", errors="replace")
            self.headers = http.client.parse_headers(self.body)
            if not 100 <= self.status < 200:
                break

    def _check_exit(self):
        try:
            status = self.process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            raise OSError("curl did not finish closing the provider response") from None
        if status:
            raise OSError("curl reported an incomplete provider response")

    def readline(self, size=-1):
        data = self.body.readline(size)
        if not data:
            self._check_exit()
        return data

    def read(self, size=-1):
        data = self.body.read(size)
        if size < 0 or not data:
            self._check_exit()
        return data

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.body.close()

    def __enter__(self):
        return self

    def __exit__(self, *error_info):
        self.close()


def curl_open(url, data, headers, timeout):
    """Use normal libcurl TLS/proxy configuration with credentials on an anonymous FD."""
    with tempfile.TemporaryFile(mode="w+b") as header_file:
        for name, value in headers.items():
            if "\r" in value or "\n" in value:
                raise ValueError("Invalid request header")
            header_file.write(f"{name}: {value}\n".encode())
        header_file.seek(0)
        fd = header_file.fileno()
        command = ["curl", "--disable", "--silent", "--show-error", "--include", "--no-buffer",
                   "--suppress-connect-headers", "--proto", "=https", "--connect-timeout", "30",
                   "--speed-limit", "1", "--speed-time", str(timeout),
                   "--header", f"@/proc/self/fd/{fd}", url]
        if data is not None:
            command.extend(["--data-binary", "@-"])
        # A curl diagnostic is not a provider result and could expose sensitive
        # header details. Keep it outside the receipts and inspect only status.
        with tempfile.TemporaryFile() as diagnostics:
            process = subprocess.Popen(command, stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=diagnostics, pass_fds=(fd,))
            try:
                if data is not None:
                    with process.stdin as inp:
                        inp.write(data)
                response = CurlResponse(process)
            except BaseException:
                if process.poll() is None:
                    process.kill()
                process.wait()
                process.stdout.close()
                raise
    if 300 <= response.status:
        raise error.HTTPError(url, response.status, response.reason, response.headers, response)
    return response


def credentials(path=None):
    values = {}
    if path is not None:
        path = Path(path)
        if not path.is_file() or path.stat().st_mode & 0o077:
            raise ValueError("Credential file must be a private regular file")
        values = json.loads(path.read_text())
    if not values.get("cloud"):
        values["cloud"] = os.environ.get("CLOUD_API_KEY", "")
    if not values.get("go"):
        values["go"] = os.environ.get("OPENCODE_GO_API_KEY", "")
    if not values.get("go"):
        auth = Path.home() / ".local/share/opencode/auth.json"
        if auth.is_file():
            values["go"] = json.loads(auth.read_text()).get("opencode-go", {}).get("key", "")
    return {name: value for name, value in values.items() if name in {"cloud", "go"}
            and isinstance(value, str) and value.strip()}


class HostedClient:
    def __init__(self, model, key):
        self.model = model
        self.provider = PROVIDERS[model]
        self.key = key
        handlers = [DirectCloudHandler(context=ssl.create_default_context()), NoRedirect()]
        # The Cloud.ru route previously passed direct TLS verification. Go uses
        # the workstation's ordinary configured network route.
        if self.provider.name == "cloud":
            handlers.insert(0, request.ProxyHandler({}))
        self.opener = request.build_opener(*handlers)

    def open(self, url, body=None, *, timeout=30, session_id=None):
        permitted = {self.provider.catalog_url, self.provider.chat_url}
        if self.provider.name == "go":
            permitted.add(GO_USAGE)
        if url not in permitted:
            raise ValueError("Unrecognized hosted API route")
        data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
        headers = {"Authorization": "Bearer " + self.key, "Accept": "application/json, text/event-stream"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if self.provider.name == "go":
            if body is not None:
                headers["User-Agent"] = "studio-gigachat-evaluation/1.0"
                headers["X-OpenCode-Session"] = session_id or uuid.uuid4().hex
            return curl_open(url, data, headers, timeout)
        return self.opener.open(request.Request(url, data=data, headers=headers), timeout=timeout)

    def completion(self, body, session_id=None):
        # This is a socket inactivity interval, not a per-attempt generation
        # deadline. Long streamed responses remain active while bytes arrive.
        return self.open(self.provider.chat_url, body, timeout=1800, session_id=session_id)

    def catalog(self):
        with self.open(self.provider.catalog_url) as reply:
            data = json.load(reply)
        rows = data.get("data", data.get("models", []))
        row = next((m for m in rows if isinstance(m, dict) and m.get("id") == self.model), None)
        if row is None:
            raise ValueError(f"Model unavailable: {self.model}")
        return {k: row[k] for k in ("id", "name", "limit", "context_length", "max_model_len",
                                    "cost", "go", "capabilities", "pricing") if k in row}

    def usage(self):
        if self.provider.name != "go":
            raise ValueError("Usage meters apply only to OpenCode Go")
        with self.open(GO_USAGE) as reply:
            return usage_meters(json.load(reply))


def usage_meters(data):
    meters = data["usage"]
    result = {}
    for name in ("rolling", "weekly", "monthly"):
        item = meters[name]
        used = item["percent"]
        if isinstance(used, bool) or not isinstance(used, (int, float)) or not 0 <= used <= 100:
            raise ValueError("Invalid OpenCode Go usage meter")
        if item["status"] not in ("ok", "rate-limited"):
            raise ValueError("Unknown OpenCode Go usage status")
        result[name] = {key: item[key] for key in ("percent", "status", "resetsAt")}
    return result


def quota_blocked(meters):
    # The usage API reports these meters independently of workspace billing
    # settings. Stop new submissions on a full meter or an explicit limit.
    return [name for name in ("rolling", "weekly", "monthly")
            if meters[name]["status"] == "rate-limited" or meters[name]["percent"] >= 100]


def retry_delay(header, fallback):
    if header:
        if re.fullmatch(r"[0-9]{1,6}", header):
            return max(fallback, int(header))
        try:
            return max(fallback, parsedate_to_datetime(header).timestamp() - time.time())
        except (OverflowError, TypeError, ValueError):
            pass
    return fallback


def cloud_completion(server, client, body, session, folder, request_id, waits):
    """Wait for an identical unadmitted request. Never replay a generated or ambiguous response."""
    queued = 0.0
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    while True:
        start = time.monotonic()
        server.wait_cloud_cooldown()
        queued += time.monotonic() - start
        try:
            response = client.completion(body, session)
        except error.HTTPError as exc:
            response = exc
        if response.status != 429:
            return response, queued
        # A refused request already held its slot throughout the previous waits.
        # Honour Retry-After even on a terminal refusal. With no provider hint,
        # leave a short cooldown for the next, unrelated conversation.
        fallback = 5 if len(waits) >= 3 else min(120, 30 * 2 ** len(waits))
        delay = retry_delay(response.headers.get("Retry-After"), fallback)
        server.defer_cloud_requests(delay)
        if len(waits) >= 3 or "application/json" not in response.headers.get("Content-Type", "").lower():
            return response, queued
        with response:
            payload = response.read()
        try:
            denial = json.loads(payload)
        except (ValueError, UnicodeError):
            denial = None
        if not (isinstance(denial, dict) and set(denial) == {"status", "message"}
                and denial["status"] == 429 and str(denial["message"]).strip().casefold() == "too many requests"):
            return error.HTTPError(client.provider.chat_url, 429, response.reason, response.headers, io.BytesIO(payload)), queued
        entry = {"time": time.time(), "request_id": request_id, "body_sha256": digest, "status": 429,
                 "raw": payload.decode(), "retry_after": response.headers.get("Retry-After"), "delay_s": delay,
                 "retry_number": len(waits) + 1}
        with (folder / "cloud-admission.jsonl").open("a", encoding="utf-8") as audit:
            audit.write(json.dumps(entry) + "\n")
            audit.flush()
            os.fsync(audit.fileno())
        waits.append(entry["retry_number"])


def quota_checkpoint(meters, phase, request_id, retry_after=None):
    blocked = quota_blocked(meters)
    if not blocked:
        return None
    try:
        resets = [datetime.fromisoformat(meters[name]["resetsAt"].replace("Z", "+00:00")) for name in blocked]
        if any(reset.utcoffset() is None for reset in resets):
            raise ValueError("The provider returned a reset time without a timezone")
        latest = max(resets).astimezone(timezone.utc)
        retry_at, retry_epoch = latest.isoformat(), latest.timestamp()
    except (AttributeError, TypeError, ValueError):
        # Recheck the authoritative usage endpoint if a reset date is unavailable.
        retry_at, retry_epoch = None, None
    return {"meters": meters, "blocked": blocked, "time": time.time(), "phase": phase,
            "request_id": request_id, "retry_at": retry_at, "retry_at_epoch": retry_epoch,
            "retry_after": retry_after}


def save_checkpoint(directory, checkpoint):
    marker = directory / "quota-checkpoint.json"
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, prefix=".quota-", delete=False) as out:
        json.dump(checkpoint, out, indent=2)
        temporary = Path(out.name)
    temporary.replace(marker)


# Only Chat Completions fields relevant to these routes may cross the relay.
PASSTHROUGH = ("messages", "tools", "tool_choice", "parallel_tool_calls", "stream",
               "stop", "response_format")


class JulyToolScopeError(ValueError):
    pass


def normalize(original, settings):
    model = settings["model"]
    provider = PROVIDERS[model]
    if not isinstance(original, dict) or not isinstance(original.get("messages"), list):
        raise ValueError("Expected a Chat Completions message list")
    if type(settings["reasoning"]) is not bool:
        raise ValueError("Reasoning must be pinned as a boolean in attempt settings")
    result = {k: original[k] for k in PASSTHROUGH if k in original}
    # Prevent client defaults from inserting an arbitrary output-token cut-off.
    result.update(model=model, temperature=0.6, top_p=0.95)
    if provider.output is not None:
        result["max_tokens"] = provider.output
    if result.get("stream"):
        result["stream_options"] = {"include_usage": True}
    messages = []
    for message in result["messages"]:
        if not isinstance(message, dict):
            raise ValueError("Invalid chat message")
        item = dict(message)
        if item.get("role") == "developer":
            item["role"] = "system"
        if item.get("role") == "assistant" and "reasoning" in item:
            thought = item.pop("reasoning")
            item.setdefault("reasoning_content", thought)
        messages.append(item)
    result["messages"] = messages
    if "tools" in result and result["tools"] is None:
        result.pop("tools")
    if "tools" in result and not isinstance(result["tools"], list):
        raise ValueError("Invalid function list")
    if settings.get("benchmark") == "swe-rebench-july-v4":
        definitions = result.get("tools", [])
        choice = result.get("tool_choice")
        if isinstance(choice, dict):
            definitions = [*definitions, choice]
        names = [tool["function"].get("name", "") for tool in definitions
                 if isinstance(tool, dict) and isinstance(tool.get("function"), dict)]
        if (settings.get("swe_websearch") is not False or any(isinstance(name, str)
                and name.casefold().replace("_", "").replace("-", "") == "websearch" for name in names)):
            raise JulyToolScopeError("july_websearch_scope_mismatch")
    if model == GIGA:
        result["chat_template_kwargs"] = {"reasoning": settings["reasoning"]}
    else:
        result["reasoning_effort"] = "high" if settings["reasoning"] else "none"
    # The host preflight can pin a verified provider-specific spelling. This
    # value comes from attempt settings, never from a client request.
    parameters = settings.get("provider_parameters")
    if parameters is not None:
        if not isinstance(parameters, dict) or set(parameters) - {
            "reasoning_effort", "reasoning", "thinking", "chat_template_kwargs", "enable_thinking"
        }:
            raise ValueError("Unexpected provider reasoning parameters")
        for field in ("chat_template_kwargs", "reasoning_effort"):
            result.pop(field, None)
        result.update(parameters)
    if "probe_max_tokens" in settings:
        if settings.get("phase") != "calibration":
            raise ValueError("Probe output caps apply only to calibration")
        cap = settings["probe_max_tokens"]
        if type(cap) is not int or not 1 <= cap <= 384000:
            raise ValueError("Invalid calibration output cap")
        result["max_tokens"] = cap
    return result


def event_records(raw, stream):
    if stream:
        for line in raw.splitlines():
            if not line.startswith(b"data:"):
                continue
            try:
                event = json.loads(line[5:].strip())
            except (UnicodeError, ValueError):
                continue
            if isinstance(event, dict):
                yield event
    else:
        try:
            event = json.loads(raw)
        except (UnicodeError, ValueError):
            return
        if isinstance(event, dict):
            yield event


def summarize(raw, stream):
    usage = allowance = model = None
    choices = {}
    final_text, thought_chars, calls = [], 0, 0
    for event in event_records(raw, stream):
        usage = event.get("usage") or usage
        returned = event.get("model")
        if isinstance(returned, str):
            model = returned
        opencode = event.get("opencode")
        if isinstance(opencode, dict) and "allowance" in opencode:
            allowance = opencode["allowance"]
        elif "opencode.allowance" in event:
            allowance = event["opencode.allowance"]
        for choice in event.get("choices", []):
            index = choice.get("index", 0)
            part = choice.get("delta") or choice.get("message") or {}
            state = choices.setdefault(index, {"index": index, "message": {}})
            if choice.get("finish_reason"):
                state["finish_reason"] = choice["finish_reason"]
            if isinstance(part.get("content"), str) and part["content"]:
                final_text.append(part["content"])
                state["message"]["content"] = "present"
            thought = part.get("reasoning_content") or part.get("reasoning") or part.get("reasoning_text")
            if isinstance(thought, str) and thought:
                thought_chars += len(thought)
                state["message"]["reasoning_content"] = "present"
            if part.get("tool_calls") or part.get("function_call"):
                calls += 1
                state["message"]["tool_calls"] = [{}]
    summary = {"usage": usage, "provider_allowance": allowance, "served_model": model,
               "content": "".join(final_text), "reasoning_chars": thought_chars, "tool_call_frames": calls,
               "finish_reasons": {str(k): v.get("finish_reason") for k, v in choices.items()},
               "raw": json.dumps({"choices": list(choices.values())})}
    return summary


def append_raw(directory, record, redact):
    # Gzip keeps the entire repeated message/tool history and provider SSE
    # without multiplying the uncompressed trace footprint on disk.
    line = (redact(json.dumps(record, ensure_ascii=False)) + "\n").encode()
    with RAW_LOCK:
        fd = os.open(directory / "model.raw.jsonl.gz", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "ab") as dest, gzip.GzipFile(fileobj=dest, mode="wb", compresslevel=3, mtime=0) as stream:
            stream.write(line)


def compact_request(body):
    fields = {k: v for k, v in body.items() if k not in ("messages", "tools")}
    fields["messages"] = [{"role": m.get("role"), "content_chars": len(str(m.get("content", ""))),
                           "tool_calls": len(m.get("tool_calls") or []),
                           "reasoning_chars": len(str(m.get("reasoning_content") or ""))}
                          for m in body.get("messages", [])]
    fields["tools"] = [{"function": {"name": t.get("function", {}).get("name")}}
                       for t in body.get("tools", [])]
    return fields


class HostedGateway(Gateway):
    # Inherited do_GET advertises only the exact model for the active attempt.
    def attempt(self):
        match = ROUTE.fullmatch(urlsplit(self.path).path)
        if match is None:
            return None
        directory = self.server.work / "attempts" / match[1]
        try:
            settings = json.loads((directory / "settings.json").read_text())
        except (OSError, ValueError):
            return None
        if settings.get("model") not in PROVIDERS or settings.get("mode") not in ("smoke", "live"):
            return None
        deadline = settings.get("deadline")
        if deadline is not None and time.time() >= deadline:
            return None
        return directory, match[2], settings

    def do_POST(self):
        attempt = self.attempt()
        if not attempt or attempt[1] != "chat/completions":
            return self.write_json({"error": "Unknown endpoint or expired attempt"}, 404)
        directory, _, settings = attempt
        scope_error = directory / "gateway-scope-error.json"
        if settings.get("benchmark") == "swe-rebench-july-v4" and scope_error.is_file():
            return self.write_json({"error": {"message": "July tool profile mismatch", "code": "july_tool_scope_mismatch"}}, 500)
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 16 * 1024 * 1024:
                raise ValueError("Invalid request size")
            body = normalize(json.loads(self.rfile.read(size)), settings)
        except JulyToolScopeError:
            marker = directory / ("gateway-scope-error-" + uuid.uuid4().hex + ".tmp")
            marker.write_text(json.dumps({"time": time.time(), "code": "july_tool_scope_mismatch"}) + "\n")
            marker.replace(scope_error)
            return self.write_json({"error": {"message": "July tool profile mismatch", "code": "july_tool_scope_mismatch"}}, 500)
        except (KeyError, TypeError, ValueError):
            return self.write_json({"error": "Invalid Chat Completions request"}, 400)

        ident = uuid.uuid4().hex
        start = time.monotonic()
        provider = PROVIDERS[settings["model"]]
        redact = self.server.redact
        raw_start = {"id": ident, "event": "start", "time": time.time(), "provider": provider.name,
                     "tools": len(body.get("tools", [])), "request": body}
        append_raw(directory, raw_start, redact)
        save_event(directory, json.loads(redact(json.dumps({**raw_start, "request": compact_request(body)},
                                                            ensure_ascii=False))))
        captured = bytearray()
        status, stage, latency, transport_error, quota = 502, None, None, None, None
        quota_after = quota_check_error = checkpoint = None
        stream = bool(body.get("stream"))
        sent, disconnected = False, False
        live = settings["mode"] == "live"
        capacity = self.server.streams[provider.name] if live else nullcontext()
        queued_at = time.monotonic()
        with capacity:
            queue_s = time.monotonic() - queued_at
            admission = []
            reply = None
            try:
                if not live:
                    media, chunks, stage = mock_reply(body, settings.get("calibration_nonce"),
                        settings if settings.get("expected") else None,
                        frontend=settings.get("case") in {"frontend", "ticket_history", "swe-rebench"},
                        shell_probe=(settings["agent"], settings["tool_probe"]) if settings.get("tool_probe") else None)
                    status = 200
                else:
                    client = self.server.clients.get(settings["model"])
                    if client is None:
                        raise RuntimeError("Provider credentials unavailable")
                    if provider.name == "go":
                        quota = client.usage()
                        checkpoint = quota_checkpoint(quota, "before_request", ident)
                        if checkpoint:
                            status = 429
                            stage = "go_quota_checkpoint"
                            transport_error = "quota_checkpoint"
                            save_checkpoint(directory, checkpoint)
                            self.write_json({"error": {"message": "Go allowance exhausted",
                                                       "code": "go_quota_checkpoint"}}, status)
                            return
                    session = settings.get("native_id") or directory.name
                    if provider.name == "cloud":
                        reply, waited = cloud_completion(self.server, client, body, session, directory, ident, admission)
                        queue_s += waited
                    else:
                        try:
                            reply = client.completion(body, session)
                        except error.HTTPError as exc:
                            reply = exc
                    status = reply.status
                    media = reply.headers.get("Content-Type", "application/json")
                    stream = "text/event-stream" in media
                    if provider.name == "go" and status in (402, 429):
                        # A 429 can also mean congestion or another policy. Read
                        # the original response and consult the allowance meter.
                        raw = reply.read()
                        retry_after = reply.headers.get("Retry-After")
                        reply.close()
                        reply = None
                        try:
                            quota_after = client.usage()
                            checkpoint = quota_checkpoint(quota_after, f"after_http_{status}", ident, retry_after)
                        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as exc:
                            quota_check_error = type(exc).__name__
                        if checkpoint:
                            captured.extend(self.server.redact_bytes(raw))
                            stage = "go_quota_checkpoint"
                            transport_error = "quota_checkpoint"
                            save_checkpoint(directory, checkpoint)
                            self.write_json({"error": {"message": "Go allowance exhausted",
                                                       "code": "go_quota_checkpoint"}}, 429)
                            return
                        stage = f"go_http_{status}" if quota_after is not None else f"go_http_{status}_unclassified"
                        chunks = (raw,)
                    else:
                        chunks = iter(reply.readline, b"") if stream else (reply.read(),)
                self.send_response(status)
                self.send_header("Content-Type", media)
                if reply is not None:
                    retry = reply.headers.get("Retry-After")
                    if retry and re.fullmatch(r"[0-9]{1,6}", retry):
                        self.send_header("Retry-After", retry)
                elif stage in ("go_http_402", "go_http_429", "go_http_402_unclassified", "go_http_429_unclassified"):
                    if retry_after and re.fullmatch(r"[0-9]{1,6}", retry_after):
                        self.send_header("Retry-After", retry_after)
                self.end_headers()
                sent = True
                for chunk in chunks:
                    if latency is None and chunk.strip():
                        latency = time.monotonic() - start
                    safe = self.server.redact_bytes(chunk)
                    captured.extend(safe)
                    # If a CLI disconnects, consume the provider's remaining
                    # stream to capture actual usage whenever it is available.
                    if not disconnected:
                        try:
                            self.wfile.write(safe)
                            self.wfile.flush()
                        except (ConnectionError, OSError):
                            disconnected = True
                            transport_error = "client_disconnected"
            except (OSError, http.client.HTTPException, ValueError, RuntimeError, KeyError, TypeError) as exc:
                cause = exc.reason if isinstance(exc, error.URLError) else exc
                transport_error = type(cause).__name__
                if isinstance(cause, OSError) and isinstance(cause.errno, int):
                    transport_error += f" errno={cause.errno}"
                if not sent:
                    status = exc.code if isinstance(exc, error.HTTPError) else 502
                    try:
                        self.write_json({"error": "Hosted model transport failed"}, status)
                    except OSError:
                        pass
            finally:
                if reply is not None:
                    reply.close()
                summary = summarize(bytes(captured), stream)
                receipt = {"id": ident, "event": "finish", "status": status,
                           "elapsed_s": round(time.monotonic() - start, 4), "first_response_s": latency,
                           "local_queue_s": round(queue_s, 4),
                           "cloud_admission_retries": len(admission),
                           "provider": provider.name, "quota_before": quota, "quota_after": quota_after,
                           "quota_check_error": quota_check_error, "quota_checkpoint": checkpoint, "stage": stage,
                           "error": transport_error, **summary}
                append_raw(directory, {**receipt, "raw": captured.decode("utf-8", errors="replace")}, redact)
                save_event(directory, json.loads(redact(json.dumps(receipt, ensure_ascii=False))))


class GatewayServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 32

    def __init__(self, socket, work, keys, *, offline=False, cloud_streams=2, cloud_min_interval=0.0):
        self.work = Path(work).resolve()
        self.keys = keys
        self.clients = {} if offline else {model: HostedClient(model, keys[provider.name])
            for model, provider in PROVIDERS.items() if keys.get(provider.name)}
        self.streams = {"go": BoundedSemaphore(3), "cloud": BoundedSemaphore(cloud_streams)}
        self.cloud_cooldown_lock = Lock()
        self.cloud_ready_at = 0.0
        self.cloud_min_interval = cloud_min_interval
        super().__init__(str(socket), HostedGateway)
        Path(socket).chmod(0o600)

    def wait_cloud_cooldown(self):
        while True:
            with self.cloud_cooldown_lock:
                now = time.monotonic()
                delay = self.cloud_ready_at - now
                if delay <= 0:
                    self.cloud_ready_at = now + self.cloud_min_interval
                    return
            time.sleep(min(delay, 30))

    def defer_cloud_requests(self, seconds):
        with self.cloud_cooldown_lock:
            self.cloud_ready_at = max(self.cloud_ready_at, time.monotonic() + seconds)

    def redact(self, text):
        for secret in self.keys.values():
            text = text.replace(secret, "[redacted]")
        return text

    def redact_bytes(self, data):
        for secret in self.keys.values():
            data = data.replace(secret.encode(), b"[redacted]")
        return data


def check(keys):
    result = {}
    for model, provider in PROVIDERS.items():
        key = keys.get(provider.name)
        if not key:
            raise ValueError(f"Missing credentials for {provider.name}")
        client = HostedClient(model, key)
        row = client.catalog()
        if provider.name == "go":
            row["usage"] = client.usage()
            row["quota_blocked"] = quota_blocked(row["usage"])
        result[model] = row
    return result


def thinking_parameters(model, enabled, cloud_field="chat_template_kwargs"):
    if model == DEEPSEEK:
        return {"reasoning_effort": "high" if enabled else "none"}
    choices = {
        "chat_template_kwargs": {"chat_template_kwargs": {"reasoning": enabled}},
        "enable_thinking": {"enable_thinking": enabled},
        "reasoning": {"reasoning": enabled},
        "thinking": {"thinking": {"type": "enabled" if enabled else "disabled"}},
        "reasoning_effort": {"reasoning_effort": "high" if enabled else "none"},
    }
    return choices[cloud_field]


def assistant_message(raw, stream):
    """Reassemble the single assistant turn so its exact tool history can be replayed."""
    text, reasoning = [], []
    calls = {}
    for event in event_records(raw, stream):
        for choice in event.get("choices", []):
            if choice.get("index", 0) != 0:
                continue
            value = choice.get("delta") or choice.get("message") or {}
            part = value.get("content")
            if isinstance(part, str):
                text.append(part)
            thought = value.get("reasoning_content") or value.get("reasoning") or value.get("reasoning_text")
            if isinstance(thought, str):
                reasoning.append(thought)
            for item in value.get("tool_calls") or []:
                index = item.get("index", 0)
                target = calls.setdefault(index, {"type": "function", "id": "",
                                                   "function": {"name": "", "arguments": ""}})
                target["id"] += item.get("id") or ""
                for field in ("name", "arguments"):
                    target["function"][field] += (item.get("function") or {}).get(field) or ""
    message = {"role": "assistant", "content": "".join(text)}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if calls:
        message["tool_calls"] = [calls[i] for i in sorted(calls)]
    return message


PILOT_TOOLS = [{"type": "function", "function": {
    "name": "get_demo_ticket", "description": "Return fixed synthetic figures for a training ticket.",
    "parameters": {"type": "object", "properties": {"ticket_id": {"type": "string"}},
                   "required": ["ticket_id"], "additionalProperties": False}}}]


def run_pilot(keys, out, models, modes, cloud_field, cap):
    """Explicit, bounded live API check outside all measured tasks."""
    out.mkdir(mode=0o700, parents=True, exist_ok=False)

    def redact(value):
        for secret in keys.values():
            value = value.replace(secret, "[redacted]")
        return value

    results = []
    for model in models:
        client = HostedClient(model, keys[PROVIDERS[model].name])
        for enabled in modes:
            folder = out / f"{client.provider.name}-{'on' if enabled else 'off'}"
            folder.mkdir(mode=0o700)
            params = thinking_parameters(model, enabled, cloud_field)
            record = {"model": model, "reasoning": enabled, "provider_parameters": params,
                      "requests": [], "passed": False}
            marker = "CHECK-" + uuid.uuid4().hex[:10]
            session_id = uuid.uuid4().hex
            messages = [{"role": "user", "content":
                "Проведи сверку учебной заявки T-41. Сначала обязательно вызови get_demo_ticket с ticket_id T-41. "
                "По её ответу рассчитай изменение суммы ноябрь к октябрю в рублях и процентах, "
                "округли процент до двух знаков. Верни сумму изменения, процент и контрольный код из результата инструмента."}]
            settings = {"model": model, "reasoning": enabled, "phase": "calibration",
                        "probe_max_tokens": cap, "provider_parameters": params}

            def step(number, current):
                body = normalize({"messages": current, "tools": PILOT_TOOLS, "stream": True}, settings)
                quota = client.usage() if client.provider.name == "go" else None
                checkpoint = quota_checkpoint(quota, "before_request", f"pilot-{number}") if quota is not None else None
                if checkpoint:
                    record["error"] = "go_quota_checkpoint"
                    save_checkpoint(folder, checkpoint)
                    record["quota_checkpoint"] = checkpoint
                    return None
                (folder / f"request-{number}.json").write_text(redact(json.dumps(body, ensure_ascii=False, indent=2)))
                started = time.monotonic()
                try:
                    reply = client.completion(body, session_id)
                except error.HTTPError as exc:
                    reply = exc
                with reply:
                    stream = "text/event-stream" in reply.headers.get("Content-Type", "")
                    raw = reply.read()
                    status = reply.status
                    retry = reply.headers.get("Retry-After")
                raw = redact(raw.decode("utf-8", errors="replace")).encode()
                (folder / f"response-{number}.raw").write_bytes(raw)
                summary = summarize(raw, stream)
                receipt = {"step": number, "status": status, "seconds": round(time.monotonic() - started, 3),
                           "quota_before": quota,
                           **{k: summary[k] for k in ("usage", "provider_allowance", "served_model",
                                                      "reasoning_chars", "tool_call_frames", "finish_reasons")}}
                record["requests"].append(receipt)
                if status != 200:
                    record["error"] = "provider_http_error"
                    if quota is not None and status in (402, 429):
                        try:
                            receipt["quota_after"] = client.usage()
                            checkpoint = quota_checkpoint(receipt["quota_after"], f"after_http_{status}",
                                                          f"pilot-{number}", retry)
                        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as exc:
                            receipt["quota_check_error"] = type(exc).__name__
                        if checkpoint:
                            record["error"] = "go_quota_checkpoint"
                            save_checkpoint(folder, checkpoint)
                            record["quota_checkpoint"] = checkpoint
                    return None
                return assistant_message(raw, stream)

            try:
                first = step(1, messages)
                if first is not None:
                    calls = first.get("tool_calls") or []
                    valid = (len(calls) == 1 and bool(calls[0]["id"]) and
                             calls[0]["function"]["name"] == "get_demo_ticket" and
                             json.loads(calls[0]["function"]["arguments"]) == {"ticket_id": "T-41"})
                    record["tool_call_valid"] = valid
                    if valid:
                        messages.extend([first, {"role": "tool", "tool_call_id": calls[0]["id"], "content":
                            json.dumps({"october_rub": 17625, "november_rub": 14382, "confirmation": marker})}])
                        last = step(2, messages)
                        if last is not None:
                            answer = last.get("content", "")
                            record["marker_returned"] = marker in answer
                            record["delta_magnitude_returned"] = "3243" in "".join(answer.split())
                            thought = sum(row["reasoning_chars"] for row in record["requests"])
                            record["reasoning_chars"] = thought
                            record["reasoning_matches_mode"] = (thought > 0) == enabled
                            record["passed"] = bool(record["marker_returned"]
                                and record["reasoning_matches_mode"] and not last.get("tool_calls")
                                and "stop" in record["requests"][-1]["finish_reasons"].values())
            except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as exc:
                record["error"] = type(exc).__name__
            (folder / "result.json").write_text(redact(json.dumps(record, ensure_ascii=False, indent=2)))
            results.append(record)
            (out / "results.json").write_text(redact(json.dumps(results, ensure_ascii=False, indent=2)))
            print(redact(json.dumps(record, ensure_ascii=False)), flush=True)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, default=Path(__file__).resolve().parent / ".work")
    parser.add_argument("--socket", type=Path)
    parser.add_argument("--credentials", type=Path)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--cloud-streams", type=int, choices=(1, 2), default=2)
    parser.add_argument("--cloud-min-interval", type=int, choices=range(31), default=0,
                        help="Minimum seconds between starts of Cloud.ru inference requests.")
    parser.add_argument("--pilot", type=Path, help="explicit live API calibration; write separate receipts")
    parser.add_argument("--pilot-model", choices=("cloud", "go", "both"), default="both")
    parser.add_argument("--pilot-mode", choices=("on", "off", "both"), default="both")
    parser.add_argument("--cloud-field", choices=("chat_template_kwargs", "enable_thinking", "reasoning",
                                                "thinking", "reasoning_effort"), default="chat_template_kwargs")
    parser.add_argument("--pilot-max-tokens", type=int, default=4096)
    args = parser.parse_args()
    keys = {} if args.offline else credentials(args.credentials)
    if args.check:
        print(json.dumps(check(keys), ensure_ascii=False, indent=2))
        return
    if args.pilot is not None:
        if args.offline or not 1 <= args.pilot_max_tokens <= 384000:
            parser.error("Pilot requires live credentials and a valid calibration cap")
        models = {"cloud": (GIGA,), "go": (DEEPSEEK,), "both": (GIGA, DEEPSEEK)}[args.pilot_model]
        modes = {"on": (True,), "off": (False,), "both": (False, True)}[args.pilot_mode]
        os.umask(0o077)
        results = run_pilot(keys, args.pilot, models, modes, args.cloud_field, args.pilot_max_tokens)
        if not all(row["passed"] for row in results):
            raise SystemExit(2)
        return
    if args.socket is None:
        parser.error("--socket is required to serve requests")
    os.umask(0o077)
    args.socket.parent.mkdir(parents=True, exist_ok=True)
    if args.socket.exists():
        raise RuntimeError("Gateway socket already exists")
    try:
        with GatewayServer(args.socket, args.work, keys, offline=args.offline, cloud_streams=args.cloud_streams,
                           cloud_min_interval=args.cloud_min_interval) as server:
            server.serve_forever()
    finally:
        args.socket.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        # Never print provider exceptions that could contain credential data.
        print(f"Hosted gateway: {type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1)
