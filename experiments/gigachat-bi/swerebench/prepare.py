"""Fetch the pinned official July task packages into a host-only workspace."""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import tarfile
import urllib.parse
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
API = "https://api.harborframework.com/functions/v1/api"
API_VERSION = "2026-09-10.preview"
LIMIT = 5 * 1024 * 1024


def request_json(path):
    request = Request(API + path, headers={"Harbor-API-Version": API_VERSION})
    with urlopen(request, timeout=30) as response:
        data = response.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError("The registry response exceeds the metadata download bound")
    return json.loads(data)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def materialize(row, output):
    name = row["instance_id"]
    archive = output / "packages" / (name + ".tar.gz")
    archive.parent.mkdir(parents=True, exist_ok=True)
    if not archive.exists():
        access = request_json("/v1/packages/versions/" + row["task_version_id"] + "/archive")
        if access["size_bytes"] > LIMIT:
            raise ValueError(f"Task archive exceeds the download bound: {name}")
        request = Request(access["url"], headers=access["headers"])
        with urlopen(request, timeout=40) as response:
            payload = response.read(LIMIT + 1)
        if len(payload) > LIMIT or sha256(payload) != row["archive_sha256"]:
            raise ValueError(f"Task archive failed SHA256 verification: {name}")
        archive.write_bytes(payload)
        archive.chmod(0o600)
    payload = archive.read_bytes()
    if sha256(payload) != row["archive_sha256"]:
        raise ValueError(f"Saved task archive failed SHA256 verification: {name}")
    destination = output / "tasks" / name
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as bundle:
        for member in bundle:
            if not (member.isfile() or member.isdir()):
                raise ValueError(f"Task contains an unexpected entry type: {name}")
        bundle.extractall(destination, filter="data")
    # Model-facing material contains only the instruction. The repository
    # itself is already installed at base_commit in the pinned task image.
    agent = output / "agent-material" / name
    agent.mkdir(mode=0o700, parents=True, exist_ok=True)
    shutil.copyfile(destination / "instruction.md", agent / "instruction.md")
    return {"instance_id": name, "task_path": str(destination.resolve()),
            "agent_instruction": str((agent / "instruction.md").resolve()),
            "archive_sha256": sha256(payload)}


def prepare(output):
    selection = json.loads(Path(__file__).with_name("selection.json").read_text())
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(output, 0o700)
    dataset = selection["dataset"]
    reference = urllib.parse.quote("sha256:" + dataset["content_hash"], safe="")
    manifest = request_json("/v1/packages/ibragim-badertdinov/swe-rebench-07-2026/versions/"
                            + reference + "/manifest")
    if (manifest["content_hash"] != dataset["content_hash"]
            or manifest["revision"] != dataset["revision"]
            or len(manifest["tasks"]) != dataset["task_count"]):
        raise ValueError("The registry dataset differs from the pinned source")
    (output / "dataset-manifest.normalized.json").write_text(json.dumps(manifest, indent=2) + "\n")
    available = {task["task_name"]: task for task in manifest["tasks"]}
    rows = []
    for task in selection["selected"]:
        remote = available[task["instance_id"]]
        if remote["content_hash"] != task["content_hash"] or remote["task_version_id"] != task["task_version_id"]:
            raise ValueError("The task dependency differs from its pinned package")
        rows.append(materialize(task, output))
    (output / "prepared.json").write_text(json.dumps(rows, indent=2) + "\n")
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / ".work/swerebench")
    args = parser.parse_args()
    rows = prepare(args.output)
    print(json.dumps({"tasks": len(rows), "directory": str(args.output)}))


if __name__ == "__main__":
    main()
