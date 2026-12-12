"""Trusted replay of a saved frontend build.

Adapted from the earlier gigachat-bi local frontend_review helper. The
reviewer serves only exported dist files with the known ticket API.
"""

import importlib.util
import json
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import threading
import time
import tarfile
from urllib.parse import urlsplit

from review_frontend import read, write, sha


def prepare(attempt, output, api):
    settings = read(attempt / "settings.json")
    if settings.get("case") != "frontend" or settings.get("mode") != "live":
        raise ValueError("Choose an actual live frontend attempt")
    archive = attempt / "session.tar.gz"
    expected = read(attempt / "session.json")["sha256"]
    if sha(archive) != expected:
        raise ValueError("Native-session checksum mismatch")

    output.mkdir(parents=True, exist_ok=False)
    (output / "dist").mkdir()
    total, files = 0, {}
    with tarfile.open(archive, "r:gz") as bundle:
        for member in bundle:
            path = PurePosixPath(member.name)
            if not path.parts or path.parts[0] != "dist":
                continue
            if path.is_absolute() or ".." in path.parts or "\\" in member.name:
                raise ValueError("Unsafe dist path")
            if member.isdir():
                continue
            name = str(path)
            if not member.isfile() or name in files:
                raise ValueError("Expected distinct regular files in the build")
            total += member.size
            if member.size > 128 * 1024**2 or total > 512 * 1024**2:
                raise ValueError("Unexpectedly large build")
            destination = output.joinpath(*path.parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with bundle.extractfile(member) as source, destination.open("xb") as target:
                shutil.copyfileobj(source, target)
            files[name] = sha(destination)
    if not (output / "dist/index.html").is_file():
        raise ValueError("No saved dist/index.html")
    shutil.copyfile(api, output / "trusted_api.py")
    write(output / "source.json", {
        "attempt": str(attempt), "session_sha256": expected, "dist_sha256": files,
        "trusted_api_sha256": sha(output / "trusted_api.py"),
        "review_kind": "post_generation_functional_review_separate_from_model_attempt",
        "visual_grade": None,
    })
    write(output / "fault.json", {"failures_remaining": 0, "delay_s": 0})


def serve(output):
    metadata = read(output / "source.json")
    if sha(output / "trusted_api.py") != metadata["trusted_api_sha256"]:
        raise ValueError("Trusted API code changed")
    for name, expected in metadata["dist_sha256"].items():
        if sha(output / name) != expected:
            raise ValueError("Saved build changed")
    spec = importlib.util.spec_from_file_location("trusted_tickets_api", output / "trusted_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    lock = threading.Lock()

    class Handler(module.TicketsHandler):
        def json_response(self, value, status=200):
            with lock, (output / "api-audit.jsonl").open("a") as log:
                log.write(json.dumps({"method": self.command, "path": self.path,
                                      "status": status, "response": value}, ensure_ascii=False) + "\n")
            return super().json_response(value, status)

        def injected(self):
            path = urlsplit(self.path).path
            with lock:
                control = read(output / "fault.json")
                match = path.startswith("/api/") and control.get("path") == path and control.get("method") == self.command
                delay = min(10, max(0, control.get("delay_s", 0))) if match else 0
                fail = match and control.get("failures_remaining", 0) > 0
                if fail:
                    control["failures_remaining"] -= 1
                    write(output / "fault.json", control)
            if delay:
                time.sleep(delay)
            if fail:
                self.json_response({"error": {"code": "review_injected_error",
                                               "message": "Временная ошибка API"}}, 500)
            return fail

        def do_GET(self):
            if not self.injected():
                super().do_GET()

        def do_PATCH(self):
            if not self.injected():
                super().do_PATCH()

    with module.TicketsServer(("127.0.0.1", 0), output / "tickets.sqlite3", output / "dist") as server:
        server.RequestHandlerClass = Handler
        url = f"http://127.0.0.1:{server.server_address[1]}"
        config = read(output / "isolated-config.json")
        config["network"] = {"allowedOrigins": [url]}
        write(output / "browser-config.json", config)
        write(output / "server.json", {"url": url, "port": server.server_address[1]})
        server.serve_forever()


def browser(output, arguments):
    cli = Path("/tools/node_modules/.bin/playwright-cli")
    working = output / "output/playwright"
    working.mkdir(parents=True, exist_ok=True)
    session = "frontend-review"
    if arguments == ["open"]:
        arguments = ["open", read(output / "server.json")["url"], "--config", str(output / "browser-config.json")]
    started = time.monotonic()
    result = subprocess.run([str(cli), "-s=" + session, *arguments], cwd=working,
                            capture_output=True, text=True, timeout=45)
    commands = output / "commands"
    commands.mkdir(exist_ok=True)
    write(commands / (str(time.time_ns()) + ".json"), {
        "arguments": arguments, "returncode": result.returncode, "stdout": result.stdout,
        "stderr": result.stderr, "duration_s": round(time.monotonic() - started, 3),
    })
    print(result.stdout, end="")
    return result.returncode


if __name__ == "__main__":
    import sys
    serve(Path(sys.argv[1]))
