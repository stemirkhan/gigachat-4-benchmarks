"""Prepare a private pinned Playwright CLI/browser for frontend capture."""

import json
import os
from pathlib import Path
import subprocess

HERE = Path(__file__).resolve().parent
WORK = HERE / ".work"
VERSION = "0.1.25"


def prepare():
    cli = WORK / "browser/node_modules/.bin/playwright-cli"
    package = WORK / "browser/node_modules/@playwright/cli/package.json"
    if not package.is_file() or json.loads(package.read_text())["version"] != VERSION:
        subprocess.run(["npm", "install", "--prefix", str(WORK / "browser"), "--no-audit", "--no-fund",
                        "@playwright/cli@" + VERSION], check=True, timeout=180)
    browsers = json.loads((WORK / "browser/node_modules/playwright-core/browsers.json").read_text())["browsers"]
    revision = next(browser["revision"] for browser in browsers if browser["name"] == "chromium-headless-shell")
    # An existing matching browser can be reused. New installations stay inside this task.
    existing = Path.home() / ".cache/ms-playwright" / ("chromium_headless_shell-" + revision)
    paths = list(existing.glob("*/chrome-headless-shell")) if existing.is_dir() else []
    if not paths:
        env = dict(os.environ, PLAYWRIGHT_BROWSERS_PATH=str(WORK / "browsers"), PLAYWRIGHT_SKIP_BROWSER_GC="1")
        subprocess.run([str(cli), "install-browser", "chromium", "--only-shell"], env=env, check=True, timeout=360)
        paths = list((WORK / "browsers" / ("chromium_headless_shell-" + revision)).glob("*/chrome-headless-shell"))
    if len(paths) != 1:
        raise ValueError("The pinned Chromium headless executable was not found")
    config = {"browser": {"browserName": "chromium", "isolated": True,
                          "launchOptions": {"executablePath": str(paths[0]), "headless": True,
                                            "args": ["--no-sandbox"]},
                          "contextOptions": {"viewport": {"width": 1440, "height": 900}}}}
    (WORK / "browser-config.json").write_text(json.dumps(config, indent=2) + "\n")
    print(json.dumps({"cli_version": VERSION, "chromium_revision": revision, "config": str(WORK / "browser-config.json")}))


if __name__ == "__main__":
    prepare()
