"""Build the versioned practice and SWE images and record their verified local IDs."""

import argparse
import fcntl
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from urllib.parse import quote
from urllib.request import urlopen


HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent
PREVIOUS = PROJECT.parent / "gigachat-bi"
MANIFEST = PROJECT / ".work/harness-images.json"

# Run inside each final image as the same unprivileged user as the agent.
CHECK = """
import hashlib, json, os, shutil, subprocess, sys, tempfile
from pathlib import Path
agents, repo, commit = sys.argv[1:]
if os.geteuid() == 0:
    raise SystemExit("Expected the unprivileged agent user")
if repo:
    head = subprocess.check_output(["git", "-C", repo, "rev-parse", "HEAD"], text=True).strip()
    changes = subprocess.check_output(["git", "-C", repo, "status", "--porcelain"], text=True)
    if head != commit or changes or Path("/tests").exists() or Path("/solution").exists():
        raise SystemExit("Unexpected SWE workspace or evaluator files")
versions = {}
with tempfile.TemporaryDirectory() as state:
    env = os.environ.copy()
    for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
                "DSH_HOME", "PI_CODING_AGENT_DIR", "OPENCODE_CONFIG_DIR"):
        env[key] = str(Path(state) / key.lower())
    for name in agents.split(","):
        version = subprocess.check_output([name, "--version"], env=env, text=True, timeout=30).strip()
        versions[name] = version.removeprefix("opencode v")
with Path(shutil.which("opencode")).open("rb") as binary:
    digest = hashlib.file_digest(binary, "sha256").hexdigest()
print(json.dumps({"versions": versions, "opencode_sha256": digest, "base_commit": commit or None}))
"""


def read(path):
    return json.loads(path.read_bytes())


def refresh():
    package = read(HERE / "package.json")
    dependencies = package["dependencies"].copy()
    for name in ("@earendil-works/pi-coding-agent", "@opencode/cli", "@deepseek-ai/dsh"):
        url = f"https://registry.npmjs.org/{quote(name, safe='@')}/latest"
        with urlopen(url, timeout=20) as response:
            release = json.load(response)
        if release["name"] != name:
            raise ValueError(f"Unexpected npm package for {name}")
        version = release["version"]
        print(f"{name} latest: {version}", flush=True)
        if name == "@opencode/cli":
            dependencies["@opencode/cli-linux-x64"] = release["optionalDependencies"]["@opencode/cli-linux-x64"]
        elif name == "@deepseek-ai/dsh" and version == package["config"]["inheritedDsh"]:
            dependencies.pop(name, None)
        else:
            dependencies[name] = version
    if dependencies == package["dependencies"]:
        return
    package["dependencies"] = dependencies
    with tempfile.TemporaryDirectory(dir=MANIFEST.parent) as temp:
        stage = Path(temp)
        (stage / "package.json").write_text(json.dumps(package, indent=2) + "\n")
        shutil.copyfile(HERE / "package-lock.json", stage / "package-lock.json")
        subprocess.run(["npm", "install", "--package-lock-only", "--ignore-scripts", "--no-audit",
                        "--no-fund", "--registry=https://registry.npmjs.org"], cwd=stage, check=True)
        for filename in ("package-lock.json", "package.json"):
            (stage / filename).replace(HERE / filename)


def image_id(ref):
    return subprocess.check_output(
        ["podman", "image", "inspect", "--format", "{{.Id}}", ref], text=True
    ).strip().removeprefix("sha256:")


def build(name, base, versions, *, tools=None, task=None):
    args = ["podman", "build", "--pull=never", "--layers", "--http-proxy=false",
            "--build-arg", f"BASE={base}", "-t", name]
    recipe = "Containerfile"
    if tools:
        recipe = "Containerfile.swe"
        args.extend(["--build-arg", f"TOOLS={tools}", "--network=none"])
    subprocess.run([*args, "-f", recipe, "."], cwd=HERE, check=True)
    ident = image_id(name)
    result = json.loads(subprocess.check_output(
        ["podman", "run", "--rm", "--pull=never", "--network=none", "--http-proxy=false",
         "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user=analyst",
         "--entrypoint=python3", ident, "-c", CHECK, ",".join(versions),
         task["working_dir"] if task else "", task["base_commit"] if task else ""],
        text=True,
    ))
    if result["versions"] != versions:
        raise RuntimeError(f"Unexpected versions in {name}: {result['versions']}")
    return {"image": name, "image_id": ident, "parent_id": base, **result}


def prepare(update):
    if update:
        refresh()
    package = read(HERE / "package.json")
    versions = {"pi": package["dependencies"]["@earendil-works/pi-coding-agent"],
                "opencode": package["dependencies"]["@opencode/cli-linux-x64"],
                "dsh": package["dependencies"].get("@deepseek-ai/dsh", package["config"]["inheritedDsh"])}
    tag = "-".join(f"{name}-{version}" for name, version in versions.items())
    source = read(PREVIOUS / "results/2026-12-06-replay.json")["image"]
    practice = build(f"localhost/studio-gigachat-708b-agents:{tag}", source, versions)
    prepared = read(PREVIOUS / ".work/swerebench/agent-images.json")
    swe = {}
    for task in read(PREVIOUS / "swerebench/selection.json")["selected"]:
        instance = task["instance_id"]
        row = build(f"localhost/studio-gigachat-708b-swe-{instance.lower()}:{tag}",
                    prepared[instance]["image_id"], {"opencode": versions["opencode"]},
                    tools=practice["image_id"], task=task)
        if row["opencode_sha256"] != practice["opencode_sha256"]:
            raise RuntimeError(f"OpenCode differs in {instance}")
        swe[instance] = row
    manifest = {"practice": practice, "swe": swe,
                "npm_lock_sha256": hashlib.sha256((HERE / "package-lock.json").read_bytes()).hexdigest()}
    with tempfile.NamedTemporaryFile(mode="w", dir=MANIFEST.parent, delete=False) as out:
        json.dump(manifest, out, indent=2)
        out.write("\n")
    Path(out.name).replace(MANIFEST)
    print(MANIFEST)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--update", action="store_true", help="refresh all three npm latest pins before building")
    args = parser.parse_args()
    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    with (MANIFEST.parent / "harness-build.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        prepare(args.update)
