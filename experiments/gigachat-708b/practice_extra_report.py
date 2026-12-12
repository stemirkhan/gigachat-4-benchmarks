"""Read-only verification and separate reporting for one balanced extra round."""

import argparse
from collections import defaultdict
import csv
import hashlib
from itertools import product
import json
from pathlib import Path
import re
import tarfile

import practice_report as primary


MAIN_RUN = primary.ROOT / ".work/practice-ten"


def round_plan(name):
    match = re.fullmatch(r"(practice|swe)-extra-r([1-9][0-9]+)", name)
    if not match:
        raise ValueError("Expected an independent practice-extra-rNN or swe-extra-rNN series")
    section, repeat = match[1], int(match[2])
    if section == "practice" and repeat >= 11:
        keys = [(model, family, case, agent, True, repeat)
                for model, (family, case), agent in product(primary.MODELS, primary.PRACTICE_CASES, primary.AGENTS)]
    elif section == "swe" and repeat >= 10:
        keys = [(model, "swe", case, "opencode", True, repeat)
                for model, case in product(primary.MODELS, primary.SWE_CASES)]
    else:
        raise ValueError("Extra repeats must begin at practical 11 or SWE 10")
    return section, repeat, keys


def frozen_inputs(main_run, historical, historical_run, attempts):
    _, inputs, profiles, provenance = primary.baseline_rows(historical, historical_run, attempts)
    main_run = Path(main_run)
    receipt, profile_path = main_run / "baseline.json", main_run / "provider-profiles.json"
    frozen = primary.read(receipt)
    expected = {case: hashlib.sha256(value["task"].encode()).hexdigest() for (_, case), value in inputs.items()}
    if (frozen.get("csv_sha256") != provenance["baseline_csv_sha256"]
            or frozen.get("audit_sha256") != provenance["baseline_audit_sha256"]
            or frozen.get("practice") != 60 or frozen.get("swe") != 4
            or frozen.get("input_sha256") != expected or frozen.get("same_inputs_as_baseline") is not True):
        raise ValueError("Primary campaign inputs are not the frozen historical inputs")
    provider_receipt = primary.read(profile_path)
    verified = {row["model"]: row["parameters"] for row in provider_receipt["verified_profiles"] if row["reasoning"] is True}
    if verified != profiles:
        raise ValueError("Primary provider profiles differ from audited historical conditions")
    provenance.update(primary_baseline_sha256=primary.verifier.sha(receipt),
                      primary_provider_profiles_sha256=primary.verifier.sha(profile_path))
    return inputs, profiles, provenance, provider_receipt


def make_extra_report(run, baseline_run=MAIN_RUN, *, historical=primary.BASELINE,
                      historical_run=primary.BASELINE_RUN, attempts=primary.ATTEMPTS):
    run, attempts = Path(run).resolve(), Path(attempts)
    section, repeat, keys = round_plan(run.name)
    if run == Path(baseline_run).resolve():
        raise ValueError("Extra report must not write into the primary campaign")
    inputs, profiles, provenance, provider_receipt = frozen_inputs(baseline_run, historical, historical_run, attempts)
    issues, warnings = [], []
    plan = primary.hosted.plan_rows(run, None)
    expected = set(keys)
    if len(plan) != len(keys) or {primary.hosted.key(row) for row in plan} != expected:
        issues.append(f"Plan does not contain the exact {len(keys)} balanced conditions of this extra round")
    if (run / "provider-profiles.json").is_file() and primary.read(run / "provider-profiles.json") != provider_receipt:
        issues.append("Extra-round provider profiles differ from the frozen primary profiles")
    provenance["plan_sha256"] = primary.verifier.sha(run / "plan.json") if (run / "plan.json").is_file() else None
    entries, provenance["ledger_sha256"] = primary.ledger_rows(run / "episodes.jsonl", issues)
    groups, episodes, seen = defaultdict(list), [], set()
    for row in entries:
        identity = primary.hosted.key(row)
        if identity not in expected or not row.get("attempt"):
            issues.append("Ledger contains an out-of-plan or missing attempt")
            continue
        path = Path(row["attempt"]).resolve()
        if path in seen:
            issues.append(f"Duplicate ledger attempt {path.name}")
            groups[identity].append({**row, "outcome": "integrity_error", "reason": "Duplicate ledger attempt"})
            continue
        seen.add(path)
        try:
            checked = primary.verify_episode(row, run, inputs, profiles, groups[identity], warnings, attempts)
        except (OSError, ValueError, KeyError, TypeError, tarfile.TarError) as error:
            checked = {**dict(zip(primary.hosted.IDENTITY, identity)), "attempt": row["attempt"],
                       "outcome": "integrity_error", "reason": f"{type(error).__name__}: {error}"}
            issues.append(f"{path.name}: {checked['reason']}")
        groups[identity].append(checked)
        episodes.append(checked)
    primary.hosted.mark_parallelism([row for row in episodes if row.get("outcome") != "integrity_error"])
    in_flight = {}
    for path in attempts.glob("hosted-*/settings.json"):
        try:
            settings = primary.read(path)
            if settings.get("series") != run.name or settings.get("mode") != "live" or path.parent.resolve() in seen:
                continue
            identity = primary.hosted.key(settings)
            if identity not in expected:
                issues.append("Unrecorded attempt lies outside the exact extra-round plan")
                continue
            if identity in in_flight:
                issues.append("Multiple unrecorded attempts for one extra-round condition")
            in_flight[identity] = ("awaiting_ledger" if (path.parent / "result.json").is_file() else
                                   "running" if (path.parent / "agent-start.json").is_file() else "dispatched")
        except (OSError, ValueError, KeyError):
            continue
    rows = [{**primary.summarize_cell(identity, groups[identity], in_flight.get(identity)), "cohort": "extra"}
            for identity in keys]
    panel = primary.panel(rows)
    ready = panel["evaluated"] == len(keys) and not issues and not warnings
    return {"series": run.name, "section": section, "repeat": repeat, "planned": len(keys), "ready": ready,
            "evaluated": panel["evaluated"], "panel": panel, "issues": issues, "warnings": warnings,
            "provenance": provenance, "rows": rows, "episodes": episodes}


def render(data):
    section = "Практика" if data["section"] == "practice" else "SWE-rebench"
    panel = data["panel"]
    lines = [f"# {section}. Дополнительный повтор № {data['repeat']}", "",
             f"Оценены {panel['evaluated']} из {panel['planned']} условий. "
             f"Обе модели оценены в {panel['paired_evaluated']} совпадающих парах. "
             "Этот повтор учитывается отдельно от основной серии.", "",
             "| Модель | Самостоятельно успешно | Функционально успешно | Оценено | План | С помощью | В работе / приёмке | Технические условия | Технические эпизоды | Остановки до старта | Медиана, с | Вход с кешем | Выход |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for model, values in panel["models"].items():
        states = values["outcomes"]
        pending = sum(states.get(name, 0) for name in ("dispatched", "running", "awaiting_ledger", "review_pending"))
        technical = states.get("technical", 0) + states.get("integrity_error", 0)
        measured = ["—" if values[field]["median"] is None else
                    f"{primary.hosted.amount(values[field]['median'])} ({values[field]['included']})"
                    for field in ("duration_s", "input_tokens_total", "output_tokens_recorded")]
        lines.append(f"| {primary.hosted.MODEL_NAMES[model]} | {states.get('passed', 0)} | {values['functional_passed']} | "
                     f"{values['evaluated']} | {values['planned']} | {values['assisted']} | "
                     f"{pending} | {technical} | {values['technical_episodes']} | {values['prestart_handoffs']} | {' | '.join(measured)} |")
    lines += ["", "| Задача | Оболочка | Модель | Исход |", "| --- | --- | --- | --- |"]
    for row in data["rows"]:
        case = primary.CASE_NAMES.get(row["case_id"], row["case_id"])
        agent = primary.AGENT_NAMES.get(row["agent"], row["agent"])
        lines.append(f"| {case} | {agent} | {primary.hosted.MODEL_NAMES[row['model']]} | {row['outcome']} |")
    go = panel["models"][primary.MODELS[1]]
    for label, key in (("Оценённые", "go_billing"), ("Ожидают приёмки", "pending_go_billing"),
                       ("Технические", "technical_go_billing"), ("Все известные", "all_known_go_billing")):
        values = go[key]
        def money(value):
            return "—" if value is None else f"${value:.6f}"
        lines += ["", f"{label} расходы Go — списание {money(values.get('go_cost_usd_recorded'))}, "
                  f"квота {money(values.get('go_allowance_usd_recorded'))}, "
                  f"квитанций со стоимостью {primary.hosted.amount(values.get('go_billing_receipts'))}."]
    lines.extend(primary.assistance_notes(data["rows"]))
    lines += ["", "В скобках указан охват медианы. Техническое исполнение и незавершённая приёмка не влияют на оценку качества. "
              "Выходные и нормализованные входные токены включены в медианы при наличии полных счётчиков API.", "",
              f"Повтор {'завершён' if data['ready'] else 'не завершён'}. "
              f"Замечаний целостности {len(data['issues'])}, предупреждений {len(data['warnings'])}.", "",
              "[Измерения](measurements.csv) · [Эпизоды](episodes.csv) · [Сводка](summary.json)", ""]
    return "\n".join(lines)


def extra_report(run, baseline_run=MAIN_RUN, *, historical=primary.BASELINE,
                 historical_run=primary.BASELINE_RUN, attempts=primary.ATTEMPTS):
    """Write only this extra round's report; the primary gate and files stay untouched."""
    run = Path(run).resolve()
    data = make_extra_report(run, baseline_run, historical=historical, historical_run=historical_run, attempts=attempts)
    output = run / "report"
    output.mkdir(parents=True, exist_ok=True)
    def table(path, columns, rows):
        def produce(stream):
            writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        primary.hosted.atomic(path, produce)
    table(output / "measurements.csv", primary.CSV_COLUMNS, data["rows"])
    table(output / "episodes.csv", (*primary.hosted.IDENTITY, "attempt", "kind", "outcome", "reason", "archive_verified",
                                    "review_verified", "assisted", "functional_outcome", "autonomous_completion",
                                    *primary.MEASURES, "usage_complete", "input_counters_available"), data["episodes"])
    summary = {key: value for key, value in data.items() if key not in ("rows", "episodes")}
    summary["provenance"].update(measurements_sha256=primary.verifier.sha(output / "measurements.csv"),
                                 episodes_sha256=primary.verifier.sha(output / "episodes.csv"))
    primary.hosted.atomic(output / "summary.json", lambda stream: stream.write(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False) + "\n"))
    primary.hosted.atomic(output / "README.md", lambda stream: stream.write(render(data)))
    return data


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--baseline-run", type=Path, default=MAIN_RUN)
    args = parser.parse_args()
    result = extra_report(args.run, baseline_run=args.baseline_run)
    print(json.dumps({key: result[key] for key in ("series", "ready", "planned", "evaluated")}, ensure_ascii=False))
