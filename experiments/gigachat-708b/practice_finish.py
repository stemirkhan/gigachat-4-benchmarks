"""Complete the approved phases after the existing practical run reaches acceptance."""

import argparse
import fcntl
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

import practice_ten as primary
from practice_bonus import additional
from practice_extra_report import extra_report
from practice_report import write_report


def pool_idle():
    with (primary.series.PREVIOUS / ".work/batch.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


def restore_host():
    receipt = primary.RUN / "host-capacity.json"
    if not receipt.is_file():
        return {}
    settings = primary.read(receipt)
    unit = settings["unit"]
    keys = ("CPUQuotaPerSecUSec", "MemoryMax", "TasksMax")
    current = {key: subprocess.check_output(
        ["systemctl", "--user", "show", unit, "-p", key, "--value"], text=True).strip() for key in keys}
    restore = []
    for key in keys:
        if current[key] != settings["target"][key]:
            continue
        previous = settings["before"][key]
        if key == "CPUQuotaPerSecUSec":
            if previous == "2s":
                restore.append("CPUQuota=200%")
        else:
            restore.append(f"{key}={previous}")
    if restore:
        subprocess.run(["systemctl", "--user", "set-property", "--runtime", unit, *restore], check=True)
    return {"unit": unit, "before_restore": current, "restored": restore}


def export_final(extra, *, practice_only=False):
    from practice_figures import build
    parent = primary.ROOT / "results"
    destination = parent / ("practice-ten-practical" if practice_only else "practice-ten-final")
    source = primary.RUN / "report"
    if destination.exists():
        if primary.digest(destination / "summary.json") != primary.digest(source / "summary.json"):
            raise RuntimeError("The previous final export belongs to a different snapshot")
        return destination
    with tempfile.TemporaryDirectory(dir=parent, prefix=".practice-export-") as temp:
        stage = Path(temp) / "bundle"
        stage.mkdir()
        build(source, stage / "figures")
        files = ("measurements.csv", "episodes.csv", "summary.json", "README.md")
        for item in files:
            shutil.copyfile(source / item, stage / item)
        with (stage / "README.md").open("a", encoding="utf-8") as out:
            out.write("\n[Графики по задачам и оболочкам](figures/README.md)\n")
            if practice_only:
                out.write("\nДополнительные 32 прогона SWE-rebench отложены по решению автора.\n")
            if extra:
                out.write("\n## Дополнительные круги\n\n")
            for name in sorted(extra):
                sub = stage / "extra" / name
                sub.mkdir(parents=True)
                for item in files:
                    shutil.copyfile(primary.WORK / name / "report" / item, sub / item)
                out.write(f"- [{name}](extra/{name}/README.md) — {extra[name]['conditions']} условий.\n")
        stage.rename(destination)
    return destination


def advance(slots):
    if not pool_idle():
        return "practical or benchmark worker is still active"
    main = write_report(primary.RUN)
    if not main["practice_complete"]:
        if main["issues"] or main["warnings"]:
            raise RuntimeError("Practical audit requires diagnosis before rescheduling")
        remaining = [row for row in main["rows"] if row["family"] != "swe"
                     and row["outcome"] in ("not_run", "technical")]
        if remaining:
            try:
                primary.run("practice", slots)
            except primary.PendingTechnicalConditions as error:
                return str(error)
            main = write_report(primary.RUN)
        return f"practical results assessed {main['practice']['evaluated']}/300"
    practice_only = primary.swe_deferred()
    extra_stopped = primary.extra_stopped()
    phases = ("practice",) if practice_only else ("practice", "swe")
    for phase in phases:
        if phase == "swe" and main["swe"]["evaluated"] != 36:
            try:
                primary.run("swe", 2)
            except primary.PendingTechnicalConditions as error:
                return str(error)
            main = write_report(primary.RUN)
            if main["swe"]["evaluated"] != 36 or main["issues"] or main["warnings"]:
                return "SWE evaluations await verification"
        if not extra_stopped:
            try:
                bonus = additional(phase, slots)
            except primary.PendingTechnicalConditions as error:
                return str(error)
            if bonus.get("awaiting_review"):
                return f"independent acceptance pending in {bonus['awaiting_review']}"
    if main["issues"] or main["warnings"]:
        raise RuntimeError("The final audit still has outstanding discrepancies")
    extra = {}
    for accepted in sorted((primary.RUN / "extra").glob("*-accepted.json")):
        name = accepted.name.removesuffix("-accepted.json")
        if (primary.WORK / name / "cancelled-by-user.json").is_file():
            continue
        report = extra_report(primary.WORK / name)
        if not report["ready"]:
            raise RuntimeError(f"Unfinished accepted optional round: {name}")
        extra[name] = {"conditions": report["evaluated"],
                       "summary_sha256": primary.digest(primary.WORK / name / "report/summary.json")}
    exported = export_final(extra, practice_only=practice_only)
    receipt = {"time": time.time(), "practice_total": main["practice"]["evaluated"],
               "swe_total": main["swe"]["evaluated"], "extra": extra,
               "additional_swe_deferred": practice_only,
               "export_directory": str(exported),
               "summary_sha256": primary.digest(exported / "summary.json"),
               "charts_sha256": primary.digest(exported / "figures/sha256.json"),
               "host": restore_host()}
    primary.series.atomic_json(primary.RUN / ("practice-complete.json" if practice_only else "complete.json"), receipt)
    return "complete"


def finish(slots):
    run = primary.RUN
    with (run / "continuation.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        prior = None
        while not (run / ("practice-complete.json" if primary.swe_deferred() else "complete.json")).exists():
            capacity = run / "scale-four-result.json"
            measured_slots = primary.read(capacity)["slots_selected"] if capacity.exists() else 2
            state = advance(min(slots, measured_slots))
            if state != prior:
                print(state, flush=True)
                primary.series.atomic_json(run / "continuation.json", {"time": time.time(), "state": state})
                prior = state
            if state == "complete":
                return
            time.sleep(45)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--slots", choices=(2, 4), type=int, default=4,
                        help="Maximum optional practical slots, limited to measured host capacity.")
    finish(parser.parse_args().slots)
