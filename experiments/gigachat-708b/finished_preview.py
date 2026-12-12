"""Close a generated Vite preview only after OpenCode has reported a final answer."""

import json
import os
from pathlib import Path
import signal
import time


def finished_job(events):
    if len(events) < 3:
        return None
    text, stop, waiting = events[-3:]
    if (text.get("type") != "text" or not (text.get("part") or {}).get("text", "").strip()
            or stop.get("type") != "step_finish" or stop.get("part", {}).get("reason") != "stop"
            or waiting.get("type") != "background_wait" or not text.get("sessionID")
            or not text["sessionID"] == stop.get("sessionID") == waiting.get("sessionID")):
        return None
    jobs = waiting.get("jobs") or []
    if len(jobs) == 1 and jobs[0].get("kind") == "shell" and "npm run dev" in jobs[0].get("title", ""):
        return jobs[0].get("id")
    return None


def close_finished_preview(folder):
    receipt = folder / "preview-shutdown.json"
    if receipt.exists():
        return
    with (folder / "stdout.log").open("rb") as stream:
        stream.seek(max(0, stream.seek(0, os.SEEK_END) - 131072))
        lines = stream.read().splitlines()[-3:]
    try:
        events = [json.loads(line) for line in lines]
    except (ValueError, UnicodeError):
        return
    job = finished_job(events)
    if not job:
        return
    matches = []
    for process in Path("/proc").iterdir():
        if not process.name.isdecimal():
            continue
        try:
            argv = (process / "cmdline").read_bytes().split(bytes([0]))
            if (len(argv) >= 2 and os.path.basename(argv[0]) == b"node" and argv[1] == b"/job/node_modules/.bin/vite"
                    and os.readlink(process / "cwd") == "/job"):
                matches.append(int(process.name))
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
    if len(matches) == 1:
        try:
            os.kill(matches[0], signal.SIGTERM)
        except ProcessLookupError:
            return
        receipt.write_text(json.dumps({"job_id": job, "preview_pid": matches[0], "agent_final_stop_ms": events[-2]["timestamp"],
                                       "background_wait_ms": events[-1]["timestamp"], "closed_unix": time.time()}) + "\n")
