"""Record a generated frontend with the local Playwright CLI and a fresh supplied API."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "runner"))
from run import sandbox


def click_ticket(snapshot, command, title):
    """Resolve the current accessibility reference each time an asynchronous list rerenders."""
    for index in range(3):
        label = "before-ticket" if index == 0 else f"before-ticket-retry-{index}"
        text = snapshot(label)
        ref = next((match[1] for line in text.splitlines() if title in line and re.search(r"(button|link)", line)
                    and (match := re.search(r"\[ref=(e\d+)\]", line))), None)
        if ref is None:
            return "first_ticket_control_unavailable"
        try:
            command("click", ref)
        except subprocess.CalledProcessError as error:
            detail = (error.stdout or "") + (error.stderr or "")
            if f"Ref {ref} not found in the current page snapshot" not in detail:
                raise
        else:
            return "opened_first_api_ticket_control"
    return "first_ticket_control_rerendered_during_capture"


def capture(sandbox_id, folder):
    output = folder / "browser"
    output.mkdir(parents=True)
    cli = HERE / ".work/browser/node_modules/.bin/playwright-cli"
    config = HERE / ".work/browser-config.json"
    if not cli.is_file() or not config.is_file():
        raise RuntimeError("Prepare the pinned Playwright CLI and browser configuration before renting")
    sandbox("put", sandbox_id, str(HERE / "starter/api/server.py"), "/job/.evaluation-server.py",
            check=True, capture_output=True, timeout=30)
    start = """
import json,subprocess,time
from pathlib import Path
from urllib.request import urlopen
with Path('/job/.evaluation-server.log').open('wb') as log:
    process=subprocess.Popen(['python3','/job/.evaluation-server.py','--host','0.0.0.0','--port','8001',
                              '--db','/job/.evaluation-tickets.sqlite3','--static-dir','/job/dist'],
                             stdin=subprocess.DEVNULL,stdout=log,stderr=log,start_new_session=True)
for i in range(40):
    if process.poll() is not None:
        raise RuntimeError('Evaluation API failed to start')
    try:
        with urlopen('http://127.0.0.1:8001/api/users',timeout=1) as reply:
            if reply.status==200:break
    except OSError:time.sleep(0.2)
else:raise TimeoutError('Evaluation API did not become ready')
"""
    sandbox("exec", sandbox_id, "python3", "-c", start, check=True, capture_output=True, timeout=20)
    env = dict(os.environ, CONTAINERS_CONF_OVERRIDE=str(ROOT / "sandbox/.work/podman.conf"))
    info = json.loads(subprocess.check_output(["podman", "inspect", "sandbox-" + sandbox_id], env=env))[0]
    network = os.environ.get("STUDIO_SANDBOX_NETWORK", "gigachat-agent-net")
    networks = info["NetworkSettings"]["Networks"]
    if (not re.fullmatch(r"gigachat-agent-net(?:-(?:[1-9]|10|11))?", network)
            or set(networks) != {network} or info["OCIRuntime"] != "runsc" or info.get("Mounts")):
        raise ValueError("Browser capture requires the isolated agent workspace")
    address = networks[network]["IPAddress"]
    url = f"http://{address}:8001"
    browser_config = json.loads(config.read_text())
    browser_config["network"] = {"allowedOrigins": [url]}
    config = output / "browser-config.json"
    config.write_text(json.dumps(browser_config, indent=2) + "\n")
    prefix = ["podman", "unshare", "--rootless-netns"]
    tickets = json.loads(subprocess.check_output(
        [*prefix, "curl", "--noproxy", "*", "--fail", "--silent", "--max-time", "10", url + "/api/tickets"],
        env=env, timeout=15
    ))["tickets"]
    session = "frontend-" + sandbox_id[:8]
    log_path = output / "commands.log"

    def command(*args):
        result = subprocess.run([*prefix, str(cli), "-s=" + session, *args], cwd=output, env=env,
                                capture_output=True, text=True, timeout=45)
        with log_path.open("a") as log:
            log.write(json.dumps(list(args)) + "\n" + result.stdout + result.stderr + "\n")
        result.check_returncode()
        return result.stdout

    def snapshot(name):
        destination = output / f"{name}.yaml"
        command("snapshot", "--filename", str(destination))
        return destination.read_text()

    def search_ref(text):
        return next((match.group(1) for line in text.splitlines()
                     if re.search(r"(textbox|searchbox)", line) and re.search(r"поиск|найти|search", line, re.I)
                     and (match := re.search(r"\[ref=(e\d+)\]", line))), None)

    recording = opened = False
    actions = []
    try:
        command("open", url, "--config", str(config), "--idle-timeout", "60000")
        opened = True
        command("resize", "1440", "900")
        command("video-start", str(output / "walkthrough.webm"), "--size", "1440x900")
        recording = True
        desktop = snapshot("desktop")
        command("screenshot", "--filename", str(output / "desktop.png"), "--full-page")
        command("resize", "390", "844")
        snapshot("mobile")
        command("screenshot", "--filename", str(output / "mobile.png"), "--full-page")
        command("resize", "1440", "900")
        text = snapshot("before-search")
        ref = search_ref(text)
        if ref:
            command("fill", ref, "нет-совпадений-918274")
            text = snapshot("empty-search")
            command("screenshot", "--filename", str(output / "empty-search.png"), "--full-page")
            actions.append("entered_nonmatching_search")
            ref = search_ref(text)
            if ref:
                command("fill", ref, tickets[0]["title"])
                text = snapshot("matching-search")
                command("screenshot", "--filename", str(output / "matching-search.png"), "--full-page")
                actions.append("searched_first_api_ticket")
                ref = search_ref(text)
                if ref:
                    command("fill", ref, "")
        action = click_ticket(snapshot, command, tickets[0]["title"])
        if action == "opened_first_api_ticket_control":
            snapshot("ticket")
            command("screenshot", "--filename", str(output / "ticket.png"), "--full-page")
        actions.append(action)
        command("console", "error")
        command("requests")
    finally:
        try:
            if recording:
                command("video-stop")
        finally:
            if opened:
                command("close")
    return {"viewport_desktop": [1440, 900], "viewport_mobile": [390, 844],
            "actions": actions, "screenshots": [p.name for p in output.glob("*.png")],
            "video": "walkthrough.webm", "functional_review": "pending",
            "snapshot_contains_api_ticket_titles": sum(ticket["title"] in desktop for ticket in tickets)}
