"""Apply a patch in a fresh pinned image and execute the official July verifier."""

import argparse
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import time
import uuid

if __package__:
    from .prepare import ROOT, materialize
    from .july_scope import approved_july_task, immutable_id, OFFICIAL_CODE
else:
    from prepare import ROOT, materialize
    from july_scope import approved_july_task, immutable_id, OFFICIAL_CODE


def command(argv, **options):
    return subprocess.run(argv, check=True, timeout=options.pop("timeout", 60), **options)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def extract_july(package, destination):
    # Use only the already checked bytes, not a potentially modified extracted directory.
    with tarfile.open(fileobj=io.BytesIO(package), mode="r:gz") as archive:
        if not all(member.isfile() or member.isdir() for member in archive.getmembers()):
            raise ValueError("Unexpected official package entry")
        archive.extractall(destination, filter="data")
    if not (destination / "tests/test.sh").is_file():
        raise ValueError("The official verifier is absent from the package")


def official_reward(output, exit_code):
    """Read the binary official reward without requiring a language-specific report schema."""
    if exit_code not in (0, 1):
        raise ValueError(f"Official verifier exited with an infrastructure-level code: {exit_code}")
    reward = (output / "reward.txt").read_text().strip()
    if reward in ("0", "0.0"):
        return 0
    if reward in ("1", "1.0"):
        return 1
    raise ValueError("The official binary reward is missing or invalid")


def verify_official_image(task, inspected):
    image = immutable_id(task["official_image_id"])
    if immutable_id(inspected.get("Id")) != image:
        raise ValueError("Local official image ID differs from the approved descriptor")
    ref, digest = task["image"].rsplit("@", 1)
    repo = ref.rsplit(":", 1)[0]
    allowed = {digest}
    if task.get("platform_manifest_digest"):
        allowed.add(task["platform_manifest_digest"])
    digests = inspected.get("RepoDigests") or []
    pinned = any(f"{repo}@{value}" in digests for value in allowed)
    # A verified local import may carry its platform Digest but no RepoDigest.
    if not pinned and inspected.get("Digest") not in allowed:
        raise ValueError("Local official image has no matching pinned registry or platform digest")


def evaluate(instance_id, output, *, patch=None, control=None, workspace=None,
             july_task=None, july_workspace=None, evaluator_engine="docker"):
    july = july_task is not None or july_workspace is not None or evaluator_engine != "docker"
    if july:
        if july_task is None or july_workspace is None or evaluator_engine != "podman" or workspace is not None:
            raise ValueError("An approved July descriptor, workspace and Podman verifier are required together")
        if (control not in (None, "baseline", "oracle") or (patch is None) == (control is None)):
            raise ValueError("July evaluation requires either a saved patch or one official control")
        task, _, package = approved_july_task(instance_id, july_task, july_workspace)
        image = immutable_id(task["official_image_id"])
        revision = OFFICIAL_CODE
        source = None
    else:
        selection = json.loads(Path(__file__).with_name("selection.json").read_text())
        matches = [row for row in selection["selected"] if row["instance_id"] == instance_id]
        if len(matches) != 1:
            raise ValueError("Evaluation requires a selected frozen instance ID")
        task = matches[0]
        workspace = workspace or ROOT / ".work/swerebench"
        materialize(task, workspace)
        source = workspace / "tasks" / instance_id
        image = task["image"]
        revision = selection["official_code"]["commit"]
    engine = evaluator_engine
    output = output.resolve()
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    container = "studio-swerebench-verifier-" + uuid.uuid4().hex[:12]
    created = False
    extracted = None
    start = time.monotonic()
    result = {
        "instance_id": instance_id, "variant": control or "prediction",
        "image": task["image"], "task_content_hash": task["content_hash"],
        "task_archive_sha256": task["archive_sha256"],
        "official_harbor_revision": revision,
        "cpus": 1, "memory_mb": 4096, "network": "none", "timeout_s": 3000,
        "status": "started", "resolved": None,
    }
    if july:
        result.update(evaluator_engine=engine, official_image_id=image, instruction_sha256=task["instruction_sha256"],
                      registry_instruction_sha256=task["registry_instruction_sha256"],
                      prompt_kind="official_original", language=task["language"])
    try:
        if july:
            extracted = tempfile.TemporaryDirectory(prefix="official-july-package-", dir=output.parent)
            source = Path(extracted.name)
            extract_july(package, source)
            inspected = json.loads(command([engine, "image", "inspect", image], capture_output=True, text=True).stdout)[0]
            verify_official_image(task, inspected)
        containment = ["--http-proxy=false", "--cap-drop=ALL", "--security-opt=no-new-privileges"] if july else []
        command([engine, "create", "--pull=never", "--name", container, "--network", "none", "--cpus", "1",
                 "--memory", "4g", *containment, "--workdir", task["working_dir"], image, "sleep", "infinity"],
                capture_output=True)
        created = True
        command([engine, "start", container], capture_output=True)
        base = command([engine, "exec", container, "git", "rev-parse", "HEAD"],
                       capture_output=True, text=True).stdout.strip()
        expected_base = task["base_commit"] if july else json.loads((source / "tests/config.json").read_text())["base_commit"]
        if july and (source / "tests/config.json").is_file():
            recorded_base = json.loads((source / "tests/config.json").read_text()).get("base_commit")
            if recorded_base and recorded_base != expected_base:
                raise ValueError("Package base commit differs from the approved descriptor")
        result["base_commit"] = base
        if base != expected_base:
            raise ValueError("The task image is not checked out at its declared base commit")
        if july:
            clean = command([engine, "exec", container, "git", "status", "--porcelain", "--untracked-files=all"],
                            capture_output=True, text=True).stdout.strip()
            if clean:
                raise ValueError("The official image checkout is not pristine")
        with (output / "stdout.log").open("wb") as log:
            if patch is not None:
                result["prediction_sha256"] = digest(patch)
                if july and not patch.stat().st_size:
                    result["patch_applied"] = True  # An empty diff leaves the pristine checkout untouched.
                else:
                    command([engine, "cp", str(patch.resolve()), container + ":/tmp/model.patch"],
                            stdout=log, stderr=log)
                    applied = subprocess.run([engine, "exec", container, "git", "apply", "/tmp/model.patch"],
                                             stdout=log, stderr=log, timeout=60)
                    result["patch_applied"] = applied.returncode == 0
                if not result["patch_applied"]:
                    if july:
                        raise ValueError("Saved patch cannot be applied to the official pinned image")
                    result.update(status="invalid_patch", resolved=False)
                    return result
            elif control == "oracle":
                command([engine, "cp", str(source / "solution") + "/.", container + ":/solution"],
                        stdout=log, stderr=log)
                command([engine, "exec", container, "bash", "/solution/solve.sh"],
                        stdout=log, stderr=log, timeout=3000)
            # Hidden tests are introduced only after the prediction/oracle patch.
            command([engine, "cp", str(source / "tests") + "/.", container + ":/tests"],
                    stdout=log, stderr=log)
            command([engine, "exec", container, "mkdir", "-p", "/logs/verifier"], stdout=log, stderr=log)
            evaluated = subprocess.run([engine, "exec", container, "bash", "/tests/test.sh"],
                                       stdout=log, stderr=log, timeout=3000)
            result["verifier_exit_code"] = evaluated.returncode
        command([engine, "cp", container + ":/logs/verifier/.", str(output)], capture_output=True)
        if july:
            reward = official_reward(output, evaluated.returncode)
            result.update(status="evaluated", resolved=bool(reward), reward=reward,
                          reward_sha256=digest(output / "reward.txt"))
        else:
            report = json.loads((output / "report.json").read_text())
            reward = (output / "reward.txt").read_text().strip()
            if reward not in {"0", "1"} or (reward == "1") != report["resolved"]:
                raise ValueError("The official report and reward disagree")
            result.update(status="evaluated", resolved=report["resolved"], reward=int(reward),
                          fail_to_pass_ok=report["fail_to_pass_ok"], pass_to_pass_ok=report["pass_to_pass_ok"],
                          parsed_counts=report["parsed_counts"])
    except (OSError, ValueError, KeyError, tarfile.TarError, subprocess.SubprocessError) as error:
        result.update(status="environment_error", resolved=None, error=type(error).__name__ + ": " + str(error))
    finally:
        result["duration_s"] = round(time.monotonic() - start, 3)
        try:
            if created:
                cleanup = subprocess.run([engine, "rm", "-f", container], capture_output=True, timeout=30)
                result["container_removed"] = cleanup.returncode == 0
                if july and not result["container_removed"]:
                    result.update(status="environment_error", resolved=None, error="Official verifier container cleanup failed")
        except (OSError, subprocess.SubprocessError) as error:
            result.update(status="environment_error", resolved=None, container_removed=False,
                          error="Official verifier cleanup: " + type(error).__name__)
        finally:
            if extracted is not None:
                extracted.cleanup()
        (output / "evaluation.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance", "--task", dest="instance_id", required=True)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--patch", type=Path)
    inputs.add_argument("--control", choices=("baseline", "oracle"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, default=ROOT / ".work/swerebench")
    args = parser.parse_args()
    result = evaluate(args.instance_id, args.output, patch=args.patch, control=args.control, workspace=args.workspace)
    print(json.dumps(result))
    return int(result["status"] == "environment_error")


if __name__ == "__main__":
    raise SystemExit(main())
