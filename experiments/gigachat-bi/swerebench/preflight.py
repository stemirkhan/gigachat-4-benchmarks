"""Validate empty-patch and oracle controls sequentially before paid inference."""

import argparse
import json
from pathlib import Path
import subprocess

from evaluate import evaluate
from prepare import ROOT, prepare


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--pull-images", action="store_true")
    args = parser.parse_args()
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    workspace = ROOT / ".work/swerebench"
    prepare(workspace)
    selection = json.loads(Path(__file__).with_name("selection.json").read_text())
    controls = []
    for task in selection["selected"]:
        name = task["instance_id"]
        if args.pull_images:
            with (args.output / (name + "-pull.log")).open("w") as log:
                subprocess.run(["docker", "pull", task["image"]], check=True, timeout=600,
                               stdout=log, stderr=subprocess.STDOUT)
        baseline = evaluate(name, args.output / name / "baseline", control="baseline", workspace=workspace)
        oracle = evaluate(name, args.output / name / "oracle", control="oracle", workspace=workspace)
        valid = (baseline["status"] == oracle["status"] == "evaluated"
                 and baseline["resolved"] is False and baseline["pass_to_pass_ok"] is True
                 and oracle["resolved"] is True)
        controls.append({"instance_id": name, "valid": valid, "baseline": baseline, "oracle": oracle})
        (args.output / "controls.json").write_text(json.dumps(controls, indent=2) + "\n")
        print(json.dumps({"instance_id": name, "valid": valid}), flush=True)
    return int(not all(row["valid"] for row in controls))


if __name__ == "__main__":
    raise SystemExit(main())
