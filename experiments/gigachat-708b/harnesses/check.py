"""Check stock CLIs in OpenSandbox with local scripted model replies and the real Superset MCP."""

import argparse
from datetime import datetime, timezone
import fcntl
from pathlib import Path
import secrets
import sys
import time

from prepare import MANIFEST, PREVIOUS, read

sys.path.insert(0, str(PREVIOUS / "runner"))
import calibration
import run as lab
from score import final_message, json_lines


MODELS = ("GigaChat/GigaChat-4-708B-A41", "deepseek-v4.1-flash")
AGENTS = ("pi", "opencode", "dsh")


def probe(agent, model, image, kind, tracker, workdir="/job"):
    nonce = secrets.token_hex(16)
    ident = f"flagship-{agent}-{kind}-{nonce[:12]}"
    folder = lab.WORK / "attempts" / ident
    folder.mkdir(mode=0o700, parents=True)
    via_mcp = kind == "mcp"
    expected = calibration.expected(nonce) if via_mcp else nonce
    prompt = calibration.prompt(nonce) if via_mcp else "Создай и прочитай тестовый файл. Верни его содержимое."
    # This deadline belongs to the local fixture. No inference credentials or remote model are involved.
    settings = {"mode": "smoke", "protocol": 7, "agent": agent, "model": model,
                "deadline": time.time() + 180, "task": prompt, "image": image,
                "case": "calibration" if via_mcp else "ticket_history"}
    if via_mcp:
        settings["calibration_nonce"] = nonce
        pending = tracker.with_suffix(".new")
        lab.json_file(pending, {"token": expected, "receipt": str(folder / "mcp-receipt.txt")})
        pending.replace(tracker)
    else:
        settings["tool_probe"] = nonce
    lab.json_file(folder / "settings.json", settings)

    box = None
    status = None
    try:
        created = lab.sandbox("create", "--trial", ident, image, capture_output=True, text=True,
                              check=True, timeout=70)
        box = created.stdout.strip().splitlines()[-1]
        with (folder / "stdout.log").open("wb") as out, (folder / "stderr.log").open("wb") as err:
            cli = lab.sandbox("exec", "--timeout-seconds", "120", box, "env",
                              f"BI_MCP_ENABLED={int(via_mcp)}", f"BI_WORKDIR={workdir}",
                              "python3", "/opt/run_agent.py", agent, f"http://inference:8080/r/{ident}/v1",
                              model, prompt, stdout=out, stderr=err, timeout=135)
        if cli.returncode:
            raise RuntimeError(f"{agent} exited with {cli.returncode}; see {folder}")
        if via_mcp:
            verified = all(calibration.evaluate(folder, agent, nonce).values())
            required_stage = "verified_calibration"
        else:
            marker = lab.sandbox("exec", box, "cat", "/job/.tool-probe", capture_output=True,
                                 text=True, timeout=20)
            verified = marker.returncode == 0 and marker.stdout.strip() == expected
            required_stage = "tool_probe_done"
        stages = [row.get("stage") for row in json_lines(folder / "model.jsonl") if row.get("event") == "finish"]
        if not (verified and required_stage in stages and expected in final_message(folder, agent)):
            raise RuntimeError(f"Unverified {kind} for {agent} / {model}: {stages}; see {folder}")
    finally:
        if via_mcp:
            tracker.unlink(missing_ok=True)
        if box:
            try:
                status = lab.export_session(box, folder)
            finally:
                lab.sandbox("delete", box, check=True, capture_output=True, timeout=30)
    if status != "saved":
        raise RuntimeError(f"Missing native session: {folder}")
    return {"agent": agent, "model_id": model, "check": kind, "image_id": image, "passed": True,
            "attempt": ident, "session_sha256": read(folder / "session.json")["sha256"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", choices=("all", "practice", "swe"), default="all")
    args = parser.parse_args()
    images = read(MANIFEST)
    # The shared gateway and export helpers use WORK for their local Unix socket and per-run receipts.
    lab.WORK = MANIFEST.parent
    group = lab.WORK / "harness-checks" / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                                          + "-" + secrets.token_hex(3))
    group.mkdir(mode=0o700, parents=True)
    checks = []
    probes = []
    if args.scope != "swe":
        for model in MODELS:
            for agent in AGENTS:
                for kind in ("shell", "mcp"):
                    probes.append((agent, model, images["practice"]["image_id"], kind, "/job"))
    if args.scope != "practice":
        for task in read(PREVIOUS / "swerebench/selection.json")["selected"]:
            image = images["swe"][task["instance_id"]]["image_id"]
            probes.append(("opencode", MODELS[0], image, "shell", task["working_dir"]))
    with (PREVIOUS / ".work/batch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with lab.private_services(owner=group) as tracker:
            for agent, model, image, kind, workdir in probes:
                result = probe(agent, model, image, kind, tracker, workdir)
                checks.append(dict(result, working_dir=workdir))
                lab.json_file(group / "checks.json", checks)
                print(model, agent, kind, workdir, "OK", flush=True)
    print(group / "checks.json")


if __name__ == "__main__":
    main()
