#!/bin/sh
set -eu

cd "$(dirname "$0")"
work="$PWD/.work"
mkdir -p "$work"
job=$(mktemp -d "$work/build.XXXXXXXX")
cp -R starter/. "$job/"

cd "$job"
npm ci --no-audit --no-fund
npm run build

tar -czf "$work/frontend-template.tar.gz.new" --exclude=./dist --exclude=__pycache__ -C "$job" .
mv "$work/frontend-template.tar.gz.new" "$work/frontend-template.tar.gz"
cd "$work"
sha256sum frontend-template.tar.gz > frontend-template.tar.gz.sha256
python3 - "$job" <<'PY'
import hashlib
import json
from pathlib import Path
import subprocess
import sys

job = Path(sys.argv[1])

def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()

files = {
    path.relative_to(job).as_posix(): digest(path)
    for path in job.rglob("*")
    if path.is_file() and "__pycache__" not in path.parts
    and path.relative_to(job).parts[0] not in {"node_modules", "dist"}
}
manifest = {
    "task_sha256": digest(Path("../task.txt")),
    "template_sha256": digest(Path("frontend-template.tar.gz")),
    "source_sha256": files,
    "node_version": subprocess.check_output(["node", "--version"], text=True).strip(),
    "npm_version": subprocess.check_output(["npm", "--version"], text=True).strip(),
    "build": "passed",
}
Path("frontend-template.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
PY
printf '%s\n' "$job"
cat frontend-template.tar.gz.sha256
