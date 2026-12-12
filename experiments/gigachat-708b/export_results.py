"""Export only a fully audited hosted experiment from a read-only series snapshot."""

import argparse
from collections import Counter, defaultdict
import csv
import json
from pathlib import Path
import re
import shutil
from statistics import median
import tempfile

import hosted_report as report
from verify_series import EXPECTED, sha, verify_final


DEFAULT_OUTPUT = report.ROOT / "results/series-2026-12-06"
SNAPSHOT = ("episodes.jsonl", "plan.json", "provider-profiles.json", "go-usage-before.json", "go-usage-after.json",
            "provider-catalogs.json", "cloud-pacing-handoff.json", "cloud-admission-handoff.json", "parallel-launches.jsonl",
            "swe-policy.json", "calibration-accounting.json")
ASSESSMENTS = ("table_status", "memo_review", "history_passed", "regression_passed", "build", "functional_review",
               "frontend_checks_passed", "frontend_checks_failed", "swe_resolved")
USAGE = ("duration_s", "elapsed_with_setup_s", "model_requests", "requests_with_usage", "input_tokens_total",
         "input_tokens_recorded", "cached_input_tokens_recorded", "output_tokens_recorded", "reasoning_tokens_recorded",
         "reasoning_usage_receipts", "cache_details_omitted", "gateway_queue_seconds", "gateway_queue_receipts",
         "cloud_admission_retries")
GO = ("go_cost_usd_recorded", "go_list_cost_usd_recorded", "go_allowance_usd_recorded", "go_billing_receipts")
TECHNICAL = ("duration_s", "elapsed_with_setup_s", "model_requests", "input_tokens_total", "output_tokens_recorded")
COLUMNS = (*report.IDENTITY, "attempt_id", "outcome", *ASSESSMENTS, *USAGE, "usage_complete", "input_counters_available",
           "parallelism_observed", "timing_mode", "agent_overlap_s", "technical_episodes", *GO,
           *(f"technical_{field}" for field in TECHNICAL))


def attempt_id(path):
    value = Path(path).name.rsplit("-", 1)[-1]
    if not re.fullmatch(r"[a-f0-9]{12}", value):
        raise ValueError("Invalid hosted attempt identifier")
    return value


def compact_rows(measurements, audit):
    eligible = [row for row in measurements if row["eligible"] is True]
    cells = {report.key(row): row for row in audit["completed_conditions"]}
    if len(eligible) != len(cells) or Counter(row["family"] for row in eligible) != EXPECTED:
        raise ValueError("Generated measurements do not have the full audited coverage")
    result = []
    for row in eligible:
        final = cells.pop(report.key(row))
        if Path(row["last_attempt"]).name != final["attempt"] or row["evaluation"] != final["evaluation"]:
            raise ValueError("Generated measurement and audit disagree on the final result")
        compact = {key: row.get(key) for key in COLUMNS}
        compact.update(attempt_id=attempt_id(final["attempt"]), outcome=final["model_outcome"],
                       technical_episodes=row["previous_technical_episode_count"] + row["prestart_episode_count"])
        for field in TECHNICAL:
            compact[f"technical_{field}"] = report.sum_known(row.get(prefix + field) for prefix in ("previous_", "prestart_"))
        result.append(compact)
    return result


def statistics(rows, field, complete=None):
    values = [value for row in rows if (complete is None or row.get(complete) is True)
              and (value := report.number(row.get(field))) is not None]
    return {"median": median(values) if values else None, "included": len(values), "conditions": len(rows)}


def grouped_results(compact):
    grouped = defaultdict(list)
    for row in compact:
        grouped[row["family"], row["model"]].append(row)
    groups = []
    for (family, model), rows in grouped.items():
        counts = {"passed": sum(r["outcome"] == "passed" for r in rows), "evaluated": len(rows)}
        checks = {
            "bi": {"table": ("table_status", "match"), "memo": ("memo_review", "passed")},
            "ticket_history": {"history": ("history_passed", True), "regression": ("regression_passed", True)},
            "frontend": {"build": ("build", "passed"), "functions": ("functional_review", "passed")},
            "swe": {"resolved": ("swe_resolved", True)},
        }
        counts.update({kind: sum(r.get(field) == wanted for r in rows) for kind, (field, wanted) in checks[family].items()})
        groups.append({"family": family, "model": model, "outcomes": counts,
                       "agent_seconds": statistics(rows, "duration_s"),
                       "elapsed_with_setup_seconds": statistics(rows, "elapsed_with_setup_s"),
                       "input_tokens_with_cache": statistics(rows, "input_tokens_total", "input_counters_available"),
                       "output_tokens": statistics(rows, "output_tokens_recorded", "usage_complete"),
                       "model_requests": statistics(rows, "model_requests"),
                       "timing_modes": dict(Counter(r["timing_mode"] for r in rows)),
                       "technical_episodes": sum(r["technical_episodes"] for r in rows)})
    return groups


def expense_summary(measurements):
    expense = {}
    for model in report.MODEL_NAMES:
        rows = [r for r in measurements if r.get("eligible") is True and r["model"] == model]
        parts = {}
        for name, prefixes in {"comparison": ("",), "technical": ("previous_", "prestart_"), "total": ("all_",)}.items():
            fields = (*GO, "model_requests", "requests_with_usage", "input_tokens_total", "output_tokens_recorded")
            part = {field: report.sum_known(row.get(prefix + field) for row in rows for prefix in prefixes) for field in fields}
            for field in GO[:3]:
                if part[field] is not None:
                    part[field] = round(part[field], 10)
            sources = Counter()
            for row in rows:
                for prefix in prefixes:
                    sources.update(json.loads(row.get(prefix + "go_billing_sources") or "{}"))
            part["go_billing_sources"] = dict(sources)
            parts[name] = part
        expense[model] = parts
    return expense


def agent_concurrency(ledger):
    changes = Counter()
    practical_ends, swe_starts = [], []
    for line in ledger.read_text().splitlines():
        row = json.loads(line)
        if not row.get("agent_started"):
            continue
        start = report.load_json(Path(row["attempt"]) / "agent-start.json")["time"]
        end = start + row["duration_s"]
        changes[start] += 1
        changes[end] -= 1
        if row["family"] == "swe":
            swe_starts.append(start)
        else:
            practical_ends.append(end)
    if swe_starts and practical_ends and min(swe_starts) < max(practical_ends):
        raise ValueError("A SWE request began before the last practical agent finished")
    active, previous = 0, min(changes)
    elapsed = Counter()
    for point in sorted(changes):
        elapsed[active] += point - previous
        active += changes[point]
        previous = point
    return {"peak": max(elapsed), "seconds_at_concurrency": {str(k): round(v, 3) for k, v in sorted(elapsed.items())},
            "last_practical_end_unix": max(practical_ends) if practical_ends else None,
            "first_swe_start_unix": min(swe_starts) if swe_starts else None,
            "first_agent_start_unix": min(changes), "last_agent_end_unix": max(changes),
            "wall_seconds_between_agents": round(max(changes) - min(changes), 3),
            "summed_agent_seconds": round(sum(k * v for k, v in elapsed.items()), 3)}


def operator_interventions(ledger):
    interventions = []
    for line in ledger.read_text().splitlines():
        row = json.loads(line)
        if not row.get("attempt"):
            continue
        path = Path(row["attempt"])
        receipt = path / "operator-intervention.json"
        if receipt.is_file():
            action = report.load_json(receipt)
            denied = {r["id"] for r in (json.loads(s) for s in (path / "model.jsonl").read_text().splitlines())
                      if r["event"] == "finish" and r["status"] == 429}
            identifiers = action["confirmed_429_request_ids"]
            if not identifiers or not set(identifiers).issubset(denied) or not row.get("session_verified"):
                raise ValueError(f"Unverified operator intervention: {path.name}")
            interventions.append({"attempt_id": attempt_id(path), "case_id": row["case_id"], "agent": row["agent"],
                                  "model": row["model"], "signal": action["signal"], "confirmed_http_429": len(identifiers),
                                  "archived": True, "receipt_sha256": sha(receipt)})
    return interventions


def preview_cleanups(ledger):
    results = []
    for row in map(json.loads, ledger.read_text().splitlines()):
        if not (row.get("attempt") and row["family"] == "frontend"):
            continue
        path = Path(row["attempt"])
        receipt = path / "preview-shutdown.json"
        if receipt.is_file():
            action = report.load_json(receipt)
            results.append({"attempt_id": attempt_id(path), "model": row["model"], "agent": row["agent"],
                            "agent_final_stop_ms": action["agent_final_stop_ms"], "closed_unix": action["closed_unix"],
                            "standalone_cleanup": action.get("standalone_cleanup"), "receipt_sha256": sha(receipt)})
    return results


def original_swe_runs(ledger):
    results = []
    for row in map(json.loads, ledger.read_text().splitlines()):
        if row.get("attempt") and row["family"] == "swe" and row.get("swe_websearch") is not False:
            results.append({"attempt_id": attempt_id(row["attempt"]), "model": row["model"], "case_id": row["case_id"],
                            "status": row["status"], "visible_final": row["visible_final"], "resolved": row.get("resolved")})
    return results


def reviewed_bi_numbers(measurements, audit):
    """Keep the original CSV verdict alongside a separate reading of formatting failures."""
    by_name = {row["attempt"]: row for row in audit["attempts"]}
    reviewed = []
    for row in measurements:
        if not row.get("eligible") or row["family"] != "bi" or row.get("table_status") != "unreadable":
            continue
        path = Path(row["last_attempt"])
        receipt = path / "bi-table-review.json"
        if not receipt.is_file():
            continue
        details = report.load_json(receipt)
        reference = report.ROOT / ".work/bi-slide-v1/private/answers" / (row["case_id"] + ".json")
        expected = report.load_json(reference)["table"]
        if (by_name[path.name]["workspace_sources_sha256"]["sverka.csv"] != details["source_sha256"]
                or sha(reference) != details["reference_sha256"] or sha(path / "bi-assessment.json") != details["bi_assessment_sha256"]
                or set(expected) != set(details["rows"])):
            raise ValueError(f"Supplemental BI review does not match the saved inputs: {path.name}")
        same = 0
        total = 0
        for channel, values in expected.items():
            observed = details["rows"][channel]
            flags = [x == y for x, y in zip(observed["actual"], values, strict=True)]
            if observed["expected"] != values or observed["equal"] != flags:
                raise ValueError(f"Supplemental BI arithmetic disagrees with the frozen values: {path.name}")
            same += sum(flags)
            total += len(values)
        if (same, total) != (details["matched_cells"], details["compared_cells"]):
            raise ValueError(f"Inconsistent supplemental BI totals: {path.name}")
        reviewed.append({"attempt_id": attempt_id(path), "model": row["model"], "case_id": row["case_id"],
                         "matching_values": same, "expected_values": total, "receipt_sha256": sha(receipt)})
    return reviewed


def provenance(audit, snapshot, compact_csv):
    series_hashes = {name: sha(snapshot / name) for name in (*SNAPSHOT, "measurements.csv") if (snapshot / name).is_file()}
    for name, field in (("episodes.jsonl", "ledger_sha256"), ("plan.json", "plan_sha256"),
                        ("provider-profiles.json", "provider_profiles_sha256")):
        if series_hashes[name] != audit[field]:
            raise ValueError("The audited snapshot changed during export")
    attempts = {}
    for item in audit["attempts"]:
        ident = attempt_id(item["attempt"])
        if ident in attempts:
            raise ValueError("Duplicate short attempt identifier")
        attempts[ident] = {key: data for key, data in item.items() if key.endswith("_sha256")}
        for field in ("replaces_technical_attempt", "resumes_attempt"):
            if item.get(field):
                attempts[ident][field] = attempt_id(item[field])
    return {"series_sha256": series_hashes, "exported_csv_sha256": sha(compact_csv), "attempts": attempts}


def examples(measurements, audit, stage):
    audited = {item["attempt"]: item for item in audit["attempts"]}
    frontends = defaultdict(list)
    bi = {}
    for row in measurements:
        if row.get("eligible") is not True:
            continue
        attempt = Path(row["last_attempt"])
        evidence = audited[attempt.name]
        if row["family"] == "frontend" and {"desktop.png", "mobile.png"}.issubset(evidence.get("browser_artifacts_sha256", {})):
            frontends[row["agent"], row["repeat"]].append((row, attempt))
        if row["family"] == "bi":
            passed = row.get("table_status") == "match" and row.get("memo_review") == "passed"
            bi.setdefault(passed, (row, attempt))
    preferred = frontends.get(("opencode", 1), [])
    paired = preferred if len(preferred) == 2 else next((pair for pair in frontends.values() if len(pair) == 2), None)
    samples = paired or list({row["model"]: (row, attempt) for pair in frontends.values() for row, attempt in pair}.values())
    links = []
    for row, attempt in samples + list(bi.values()):
        files = (("десктоп", "browser/desktop.png"), ("мобильный", "browser/mobile.png")) if row["family"] == "frontend" else (
            ("сверка и записка", "bi-assessment.json"),)
        link = {}
        for label, name in files:
            path = attempt / name
            if path.is_file():
                filename = f"example-{attempt_id(attempt)}-{path.name}"
                shutil.copyfile(path, stage / filename)
                link[label] = filename
        if link:
            links.append({"attempt_id": attempt_id(attempt), "family": row["family"], "case_id": row["case_id"],
                          "model": row["model"], "agent": row["agent"], "repeat": row["repeat"], "files": link})
    return links


def ratio(stat, *, seconds=False):
    value = stat["median"]
    if value is None:
        return "—"
    formatted = f"{value:.1f}" if seconds else f"{value:,.1f}".removesuffix(".0").replace(",", " ")
    return f"{formatted} ({stat['included']}/{stat['conditions']})"


def render(summary):
    coverage = summary["coverage"]
    text = ["# GigaChat 708B и DeepSeek V4.1 Flash 1017", "",
            f"В итоговой серии {coverage['conditions_eligible']} проверки с включённым рассуждением. "
            f"Для {coverage['excluded_conditions_by_reason']['unconfirmed_mode']} дополнительных проверок отключение "
            "рассуждения не подтвердилось у GigaChat. Один исходный пример SWE-rebench исключён для обеих моделей.", "",
            "[Графики по задачам и агентским оболочкам](charts/README.md)", "",
            "| Задача | Модель | Пройдено | Работа, с | Вход с кешем | Выход |",
            "| --- | --- | ---: | ---: | ---: | ---: |"]
    labels = {"table": "таблица", "memo": "записка", "history": "новые тесты", "regression": "регрессия",
              "build": "сборка", "functions": "функции"}
    for group in summary["groups"]:
        counts = group["outcomes"]
        total = counts["evaluated"]
        verdict = f"{counts['passed']}/{total}"
        facets = [f"{label} {counts[key]}/{total}" for key, label in labels.items() if key in counts]
        if facets:
            verdict += " · " + ", ".join(facets)
        text.append("| " + " | ".join((report.FAMILIES[group["family"]], report.MODEL_NAMES[group["model"]], verdict,
                                       ratio(group["agent_seconds"], seconds=True), ratio(group["input_tokens_with_cache"]),
                                       ratio(group["output_tokens"]))) + " |")
    text += ["", "Время и токены — медианы по завершённым условиям, в скобках покрытие замера. Время агента включает ожидание "
             "API и работу инструментов. Условия сравнивались при разной фактической параллельности. "
             "Вход с кешем восстановлен из счётчиков API. Пропуски детализации кеша отмечены отдельно. "
             "В шестипоточной серии после ответов HTTP 429 число одновременных запросов к Cloud.ru последовательно "
             "снизили с трёх до двух, затем до одного. Интервал между стартами сначала составлял три секунды, затем пять. "
             "Для DeepSeek действовали три места. Время ожидания в шлюзе суммируется по запросам в gateway_queue_seconds, "
             "число запросов с этим замером приведено в gateway_queue_receipts. "
             "Сохранены время вместе с подготовкой, исходные счётчики и технические попытки. "
             "[64 измерения](measurements.csv) · [Сводка и SHA-256](summary.json)", "",
             "Данные Superset и сервис заявок учебные. Модели и оболочки выполняли задания через работающие API. "
             "Для фронтенда оценены функции. Внешний вид автор может сопоставить по скриншотам.", "",
             "Для SWE-rebench модели получили задания по сопровождению в OpenCode. Использованы адаптированные "
             "формулировки и официальные тесты двух пакетов — "
             + ", ".join(f"`{case}`" for case in summary["swe_instances"]) + ".", ""]
    if "concurrency" in summary:
        timing = summary["concurrency"]
        wall_h = timing["wall_seconds_between_agents"] / 3600
        agent_h = timing["summed_agent_seconds"] / 3600
        text += [f"От старта первого агента до ответа или выхода последнего прошло {wall_h:.2f} ч. "
                 f"Суммарное время всех запущенных агентов с техническими попытками составило {agent_h:.2f} ч. "
                 f"Одновременно работали до {timing['peak']} агентов.", ""]
    supplemental = summary.get("supplemental_bi_numbers", [])
    if supplemental:
        matches = sum(r["matching_values"] == r["expected_values"] for r in supplemental)
        text += [f"Дополнительно проверены числовые строки в {len(supplemental)} таблицах, отклонённых проверкой формата CSV. "
                 f"При отдельной сверке содержимого все 12 сумм совпали с эталоном в {matches} из них. "
                 "Исходная оценка формата сохранена.", ""]
    admission = summary.get("cloud_admission", {})
    if admission.get("retries"):
        text += [f"В {admission['conditions']} итоговых сессиях шлюз получил {admission['retries']} явных "
                 "HTTP 429 до выдачи моделью текста или вызова инструмента. Он зафиксировал отказы, выждал "
                 "паузу и повторил запросы с идентичным содержимым. Агент получил один ответ на каждый свой запрос. "
                 "Время ожидания входит в длительность задания.", ""]
    for item in summary.get("operator_interventions", []):
        text += [f"Один исключённый из сравнения прогон ({report.MODEL_NAMES[item['model']]}, {item['agent']}, "
                 f"{report.FAMILIES.get(item['case_id'], item['case_id'])}) остановлен оператором после "
                 f"{item['confirmed_http_429']} отказов HTTP 429. Код и нативная сессия сохранены. "
                 "Для итоговой оценки использован независимый запуск исходного задания.", ""]
    original_swe = summary.get("swe_before_search_fix", [])
    if original_swe:
        text += [f"Сохранены {len(original_swe)} исходных эпизода SWE, в которых OpenCode предлагал недоступный интерактивный "
                 "веб-поиск. Один CLI вернул ошибку после ожидания ввода. Обе модели повторили обе задачи с отключённым "
                 "веб-поиском. Патчи и оценки первого запуска доступны для сопоставления. [Исходы до исправления](summary.json)", ""]
    if summary.get("preview_cleanups"):
        text += ["В одном из прогонов OpenCode после готового ответа продолжал ждать запущенный им Vite. "
                 "Стенд закрыл предпросмотр. В журнале отдельно зафиксирован момент финального сообщения. "
                 "Попытка с ошибкой API сохранена вместе с её чистой заменой.", ""]
    go = summary["expenses"]["deepseek-v4.1-flash"]

    def dollars(value):
        return "—" if value is None else f"${value:.6f}"

    for part, title in (("comparison", "итоговые попытки"), ("technical", "технические попытки")):
        amount = go[part]
        text.append(f"- OpenCode Go, {title} — {dollars(amount['go_cost_usd_recorded'])} списано с баланса, "
                    f"{dollars(amount['go_allowance_usd_recorded'])} из квоты, {dollars(amount['go_list_cost_usd_recorded'])} по прейскуранту. "
                    f"Квитанции со стоимостью — {amount['go_billing_receipts'] or 0} из {amount['model_requests'] or 0} запросов.")
    if "calibration_go" in summary:
        pilot = summary["calibration_go"]
        text.append(f"- Калибровка Go до начала основного сравнения — {dollars(pilot['balance_usd'])} с баланса, "
                    f"{dollars(pilot['allowance_usd'])} из квоты. Биллинг получен для {pilot['billing_receipts']} "
                    f"из {pilot['requests']} запросов.")
    cloud = summary.get("cloud_tariff")
    if cloud and cloud.get("prompt_tokens_cost") == cloud.get("generated_tokens_cost") == 0:
        text.append("- В каталоге Cloud.ru на момент проверки у GigaChat 708B обе ставки за токены равнялись нулю. "
                    "Отдельного счёта за серию у нас нет. [Снимок тарифа](summary.json)")
    else:
        text.append("- Фактические списания Cloud.ru в квитанциях запросов отсутствуют.")
    text.append("")
    for item in summary["examples"]:
        links = " · ".join(f"[{label}]({path})" for label, path in item["files"].items())
        text.append(f"- {report.FAMILIES[item['family']]}, {report.MODEL_NAMES[item['model']]}, {item['agent']}, "
                    f"повтор {item['repeat']} — {links}")
    return "\n".join(text) + "\n"


def export(run, output):
    run, output = run.resolve(), output.resolve()
    with tempfile.TemporaryDirectory(prefix="hosted-snapshot-") as temporary:
        snapshot = Path(temporary)
        for name in SNAPSHOT:
            source = run / name
            if source.is_file():
                shutil.copyfile(source, snapshot / name)
        measurements = report.write(snapshot)
        audit = verify_final(snapshot)
        if audit.get("final_complete") is not True or audit.get("completed_by_family") != EXPECTED:
            raise ValueError(f"Final audit incomplete ({len(audit['completed_conditions'])}/{sum(EXPECTED.values())})")
        compact = compact_rows(measurements, audit)
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".hosted-export-", dir=output.parent) as stage_dir:
            stage = Path(stage_dir) / "results"
            stage.mkdir()
            table = stage / "measurements.csv"
            with table.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, COLUMNS)
                writer.writeheader()
                writer.writerows(compact)
            summary = {"schema_version": 1, "coverage": {k: audit[k] for k in (
                       "conditions_planned", "conditions_eligible", "eligible_by_family", "excluded_conditions_by_reason", "completed_by_family")},
                       "groups": grouped_results(compact), "expenses": expense_summary(measurements),
                       "concurrency": agent_concurrency(snapshot / "episodes.jsonl"),
                       "operator_interventions": operator_interventions(snapshot / "episodes.jsonl"),
                       "preview_cleanups": preview_cleanups(snapshot / "episodes.jsonl"),
                       "swe_before_search_fix": original_swe_runs(snapshot / "episodes.jsonl"),
                       "cloud_admission": {"retries": sum(r.get("cloud_admission_retries") or 0 for r in compact),
                                           "conditions": sum(bool(r.get("cloud_admission_retries")) for r in compact)},
                       "supplemental_bi_numbers": reviewed_bi_numbers(measurements, audit),
                       "provider_field_omissions_by_model": audit["provider_field_omissions_by_model"],
                       "swe_instances": sorted({row["case_id"] for row in compact if row["family"] == "swe"}),
                       "examples": examples(measurements, audit, stage), "provenance": provenance(audit, snapshot, table)}
            catalogs = snapshot / "provider-catalogs.json"
            if catalogs.is_file():
                catalog = report.load_json(catalogs)
                route = catalog["models"]["GigaChat/GigaChat-4-708B-A41"]
                summary["cloud_tariff"] = {"as_of": catalog["captured"], "source": route["catalog_url"], **route["metadata"]}
            calibration = snapshot / "calibration-accounting.json"
            if calibration.is_file():
                summary["calibration_go"] = report.load_json(calibration)["go"]
            for phase in ("before", "after"):
                meters = snapshot / f"go-usage-{phase}.json"
                if meters.is_file():
                    summary[f"go_quota_{phase}"] = {window: {k: meter.get(k) for k in ("percent", "status", "resetsAt")}
                                                   for window, meter in report.load_json(meters).items()
                                                   if window in ("rolling", "weekly", "monthly")}
            (stage / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False,
                                                          sort_keys=True) + "\n", encoding="utf-8")
            (stage / "README.md").write_text(render(summary), encoding="utf-8")
            if output.exists():
                if not all((output / file.name).is_file() and sha(output / file.name) == sha(file) for file in stage.iterdir()):
                    raise FileExistsError("Existing export differs; choose another output directory")
            else:
                stage.rename(output)
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--verified-final", "--проверенном-финале", action="store_true", required=True)
    args = parser.parse_args()
    try:
        print(export(args.run, args.output))
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"Export refused: {error}\n")


if __name__ == "__main__":
    main()
