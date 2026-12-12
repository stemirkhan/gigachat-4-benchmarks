"""Run the frozen BI suite on one Vast.ai rental after local checks."""

import argparse
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "gpu"))
from pilot import KIT, MODELS, Pilot, checksum, credit, instances, run
from offers import BUDGET, RESERVE, query, quote
from suite.run import PRIMARY_AGENT, choose_reasoning, prepare_inputs, run_series, tuning
from suite.fixture import BACKUPS, restore
from suite.report import collect

# Maximum BI runtime is fixed separately from variable provisioning and transfer time.
PLANNED_MINUTES = 252


def archive(folder):
    collect(folder)
    source_files = subprocess.check_output(["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", "."],
                                           cwd=ROOT, text=True).splitlines()
    with tarfile.open(folder / "source.tar.gz", "w:gz") as source:
        for name in source_files:
            source.add(ROOT / name, arcname=name, recursive=False)
    sources = {path.relative_to(folder).as_posix(): path for path in folder.rglob("*")
               if path.is_file() and path.name not in {"complete.tar.gz", "complete.tar.gz.sha256", "manifest.sha256"}}
    for series in folder.glob("runs/*/series.json"):
        for row in json.loads(series.read_text()):
            if row.get("attempt"):
                attempt = Path(row["attempt"])
                sources.update({f"attempts/{attempt.name}/{file.relative_to(attempt)}": file
                                for file in attempt.rglob("*") if file.is_file()})
    manifest = "".join(f"{checksum(path)}  {name}\n" for name, path in sorted(sources.items()))
    (folder / "manifest.sha256").write_text(manifest)
    destination = folder / "complete.tar.gz"
    with tarfile.open(destination, "w:gz") as bundle:
        for name, path in sorted(sources.items()):
            bundle.add(path, arcname=name, recursive=False)
        bundle.add(folder / "manifest.sha256", arcname="manifest.sha256")
    with tarfile.open(destination) as bundle:
        for name, path in sources.items():
            with bundle.extractfile(name) as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != checksum(path):
                    raise ValueError(f"Artifact checksum mismatch for {name}")
    (folder / "complete.tar.gz.sha256").write_text(f"{checksum(destination)}  complete.tar.gz\n")


class SuiteRental(Pilot):
    def preflight(self):
        with (ROOT / "superset/check_mcp.py").open("rb") as script, (self.folder / "mcp-check.log").open("w") as log:
            run(["docker", "compose", "--project-directory", str(ROOT / "superset"), "--env-file",
                 str(ROOT / "superset/.work/stand.env"), "exec", "-T", "mcp", "python", "-"],
                stdin=script, stdout=log, stderr=subprocess.STDOUT, timeout=45)
        prepare_inputs(self.folder)
        try:
            for alias in MODELS:
                with (self.folder / f"{alias}-smoke.log").open("w") as log:
                    run([sys.executable, "suite/run.py", "run", str(self.folder), "--mode", "smoke", "--model", alias],
                        stdout=log, stderr=subprocess.STDOUT, timeout=3300)
        finally:
            if (BACKUPS / "initial/manifest.json").exists():
                restore(BACKUPS / "initial")
        self.phase("suite_preflight_passed")

    def tune(self, alias):
        tuning(self.folder, alias)

    def measure(self, alias):
        complete = run_series(self.folder, alias, "live", datetime.fromtimestamp(self.work_deadline, timezone.utc))
        self.phase(alias + "_series_closed", all_attempts_captured=complete)
        if not complete:
            self.save(incomplete_series=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preflight-only", action="store_true")
    parser.add_argument("--offer", type=int)
    parser.add_argument("--rental-minutes", type=int, default=PLANNED_MINUTES)
    args = parser.parse_args()
    if args.rental_minutes < PLANNED_MINUTES:
        parser.error(f"The complete BI schedule needs at least {PLANNED_MINUTES} planned minutes")
    if not KIT.is_file():
        parser.error("Prepare the CUDA rental kit first")
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    folder = ROOT / ".work/suites" / ("studio-gigachat-bi-suite-" + stamp)
    folder.mkdir(parents=True, mode=0o700)
    pilot = SuiteRental(folder)
    print(folder, flush=True)
    pilot.preflight()
    if args.preflight_only:
        archive(folder)
        return 0
    if (ROOT / ".work/upstream/llama.sock").exists():
        parser.error("An inference tunnel already exists")
    if any(str(row.get("label", "")).startswith("studio-gigachat-bi-") for row in instances()):
        parser.error("A prior Studio BI instance still exists")
    cap = min(BUDGET, Decimal(str(credit())))
    candidates = sorted((quote(row) for row in query(args.offer)),
                        key=lambda row: Decimal(row["usd_per_hour_with_disk"]))
    eligible = [row for row in candidates if row["max_rental_minutes_with_reserve"] >= args.rental_minutes
                and (row["remaining_listing_minutes"] or 0) >= args.rental_minutes + 5
                and (Decimal(row["usd_per_hour_with_disk"]) * args.rental_minutes / 60
                     + Decimal(row["transfer_allowance_usd"]) + RESERVE <= cap)]
    if not eligible:
        parser.error("No offer covers the full planned suite within current credit and reserve")
    pilot.offer = eligible[0]
    pilot.offer["recommended_rental_minutes"] = args.rental_minutes
    pilot.save(offer=pilot.offer, credit_before_usd=float(cap), suite_version=3)
    exported = False
    try:
        pilot.rent()
        pilot.connect()
        pilot.prepare()
        # Both modes are measured on the setup case before any held-out answer is generated.
        for alias in MODELS:
            pilot.model(alias, [PRIMARY_AGENT], pilot.tune, label=f"{alias}-tune")
        selection = choose_reasoning(folder)
        pilot.phase("mode_frozen", **selection)
        for alias in MODELS:
            pilot.model(alias, [PRIMARY_AGENT], pilot.measure, label=f"{alias}-test", context_probe=False)
    finally:
        try:
            exported = pilot.export()
        finally:
            try:
                pilot.release(exported)
            finally:
                try:
                    if (BACKUPS / "initial/manifest.json").exists():
                        restore(BACKUPS / "initial")
                finally:
                    archive(folder)
    return int(not exported or pilot.state.get("incomplete_series", False))


if __name__ == "__main__":
    sys.exit(main())
