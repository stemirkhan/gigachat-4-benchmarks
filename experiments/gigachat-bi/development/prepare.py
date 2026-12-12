"""Freeze the working tickets service and public task as an agent input archive."""

import argparse
import hashlib
import json
from pathlib import Path
import tarfile


HERE = Path(__file__).resolve().parent


def checksum(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def prepare(output):
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    files = {path.relative_to(HERE / "starter").as_posix(): path
             for path in (HERE / "starter").rglob("*")
             if path.is_file() and "__pycache__" not in path.parts}
    source_hashes = {name: checksum(path) for name, path in sorted(files.items())}
    archive = output / "development-template.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        for name, path in sorted(files.items()):
            bundle.add(path, arcname=name, recursive=False)
    manifest = {"case": "ticket_history", "template_sha256": checksum(archive),
                "task_sha256": checksum(HERE / "task.txt"), "source_sha256": source_hashes,
                "evaluator_sha256": {path.name: checksum(path) for path in sorted((HERE / "evaluator").glob("*.py"))},
                "public_test_command": ["python3", "-m", "unittest", "discover", "-s", "tests", "-v"]}
    (output / "task.txt").write_bytes((HERE / "task.txt").read_bytes())
    (output / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    with tarfile.open(archive, "r:gz") as bundle:
        for name, expected in source_hashes.items():
            with bundle.extractfile(name) as source:
                if hashlib.file_digest(source, "sha256").hexdigest() != expected:
                    raise ValueError(f"Prepared source checksum mismatch for {name}")
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    print(json.dumps(prepare(args.output), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
