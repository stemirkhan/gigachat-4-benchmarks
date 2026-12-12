"""Check a prepared July maintenance task against the separately reviewed scope."""

import hashlib
import io
import json
from pathlib import Path
import re
import tarfile


FLAGSHIP = Path(__file__).resolve().parents[2] / "gigachat-708b"
JULY_WORKSPACE = FLAGSHIP / ".work/july-2026-v4"
REVIEWED_SCOPE = FLAGSHIP / "july/scope.json"
PACKAGE_REVIEW = FLAGSHIP / "july/package-review.json"
DATASET_HASH = "727f5d0a77a15bb4dc30b9919ff47ec0a99a932aab297bea0727537953554d6d"
DATASET_MANIFEST_HASH = "a368cbc4f2ec78c128c3684dce6935fde210150110c0da969a103045f44a5e5a"
OFFICIAL_CODE = "cf4bd0043f4e3a91847edf1b799343caf74cf182"
OPENCODE_VERSION = "2.4.5"


def immutable_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:sha256:)?[a-f0-9]{64}", value):
        raise ValueError("A pinned image ID is required")
    return value.removeprefix("sha256:")


def read_json(path):
    return json.loads(path.read_bytes())


def sha(data):
    return hashlib.sha256(data).hexdigest()


def approved_july_task(instance_id, descriptor, workspace, *, require_overlay=False):
    """Return the authorized task, exact original instruction and pinned package bytes."""
    workspace = Path(workspace).resolve()
    if workspace != JULY_WORKSPACE.resolve() or not isinstance(descriptor, dict):
        raise ValueError("July tasks require the designated reviewed workspace and descriptor")
    if not isinstance(instance_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+__[A-Za-z0-9_.-]+-\d+", instance_id):
        raise ValueError("Invalid July instance ID")
    reviewed = read_json(REVIEWED_SCOPE)
    package_review = read_json(PACKAGE_REVIEW)
    runtime = read_json(workspace / "scope.json")
    if (reviewed.get("schema_version") != 1 or runtime.get("schema_version") != 1
            or reviewed.get("source_manifest_sha256") != DATASET_MANIFEST_HASH
            or reviewed.get("dataset", {}).get("content_hash") != DATASET_HASH
            or package_review.get("schema_version") != 1 or package_review.get("dataset_content_hash") != DATASET_HASH
            or runtime.get("dataset", {}).get("content_hash") != DATASET_HASH
            or runtime.get("official_code", {}).get("commit") != OFFICIAL_CODE):
        raise ValueError("July scope does not identify the frozen dataset and verifier revision")
    matches = [row for row in reviewed["tasks"] if row["instance_id"] == instance_id]
    prepared = [row for row in runtime["approved"] if row["instance_id"] == instance_id]
    if len(matches) != 1 or matches[0].get("decision") != "allow" or len(prepared) != 1 or prepared[0] != descriptor:
        raise ValueError("July instance is not explicitly approved and prepared")
    frozen, task = matches[0], prepared[0]
    reviewed_packages = [row for row in package_review["tasks"] if row["instance_id"] == instance_id]
    if (len(reviewed_packages) != 1 or reviewed_packages[0].get("decision") != "allow"
            or reviewed_packages[0].get("archive_sha256") != task.get("archive_sha256")):
        raise ValueError("July package lacks explicit approval of these exact archive bytes")
    package_card = reviewed_packages[0]
    if task.get("scope") != "ordinary_maintenance" or any(task.get(k) != frozen.get(k) or not task.get(k)
            for k in ("instance_id", "task_version_id", "content_hash", "language")):
        raise ValueError("Prepared task does not match the reviewed card")
    registry_hash = frozen["instruction_sha256"]
    file_hash = frozen.get("package_instruction_sha256", registry_hash)
    if (task.get("registry_instruction_sha256") != registry_hash or task.get("instruction_sha256") != file_hash
            or package_card.get("instruction_sha256", registry_hash) != registry_hash
            or package_card.get("package_instruction_sha256", registry_hash) != file_hash):
        raise ValueError("Registry and archived instruction hashes differ from the separately reviewed cards")
    if any(not isinstance(task.get(k), str) or not re.fullmatch(r"[a-f0-9]{64}", task[k])
           for k in ("content_hash", "archive_sha256", "instruction_sha256", "registry_instruction_sha256")):
        raise ValueError("July task digests must be pinned SHA256 values")
    if frozen.get("archive_sha256") and task["archive_sha256"] != frozen["archive_sha256"]:
        raise ValueError("Prepared package differs from the reviewed archive")
    if (not isinstance(task.get("image"), str) or not re.fullmatch(r"docker\.io/swerebenchv2/[a-z0-9_.-]+:[a-z0-9_.-]+@sha256:[a-f0-9]{64}", task["image"])
            or not isinstance(task.get("base_commit"), str) or not re.fullmatch(r"[a-f0-9]{40}", task["base_commit"])
            or not isinstance(task.get("working_dir"), str) or not re.fullmatch(r"/[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)*", task["working_dir"])
            or ".." in Path(task["working_dir"]).parts):
        raise ValueError("July task must identify its official immutable image and base checkout")
    for field in ("image", "base_commit", "working_dir"):
        if frozen.get(field) and task[field] != frozen[field]:
            raise ValueError(f"Prepared task differs from the reviewed {field}")
    immutable_id(task.get("official_image_id"))
    if task.get("config_digest") and immutable_id(task["config_digest"]) != immutable_id(task["official_image_id"]):
        raise ValueError("Local official image ID differs from its pinned configuration digest")
    if task.get("platform_manifest_digest"):
        immutable_id(task["platform_manifest_digest"])
    if require_overlay:
        immutable_id(task.get("overlay_image_id"))
        if task.get("opencode_version") != OPENCODE_VERSION:
            raise ValueError("July overlay must use the experiment's pinned OpenCode version")
        if task.get("opencode_sha256"):
            immutable_id(task["opencode_sha256"])
    package_path = workspace / "packages" / (instance_id + ".tar.gz")
    instruction_path = workspace / "tasks" / instance_id / "instruction.md"
    package, instruction = package_path.read_bytes(), instruction_path.read_bytes()
    if sha(package) != task["archive_sha256"] or sha(instruction) != task["instruction_sha256"]:
        raise ValueError("July package or original instruction changed")
    if file_hash != registry_hash and (frozen.get("package_instruction_relation") != "crlf_line_endings_normalized_in_manifest"
            or sha(instruction.replace(b"\r\n", b"\n")) != registry_hash):
        raise ValueError("The approved archive and registry instruction differ beyond CRLF line endings")
    with tarfile.open(fileobj=io.BytesIO(package), mode="r:gz") as archive:
        members = [item for item in archive if Path(item.name) == Path("instruction.md")]
        if len(members) != 1 or not members[0].isfile():
            raise ValueError("Official archive has no unique original instruction")
        with archive.extractfile(members[0]) as source:
            if source.read() != instruction:
                raise ValueError("Original instruction disagrees with the approved package")
    return task, instruction.decode("utf-8"), package
