"""Build the final three figures from the verified practical report snapshot."""

import argparse
from collections import Counter, defaultdict
import csv
import hashlib
import io
import json
import math
from pathlib import Path
from statistics import median, quantiles
import tempfile

import practice_report as report
import quality_figure as style
from chart_data import fmt


CASES = {
    "case-01": ("Ошибка", "в отчёте"),
    "case-02": ("Снижение", "поступлений"),
    "case-03": ("Неполный", "месяц"),
    "ticket_history": ("История", "заявок"),
    "frontend": ("Панель", "сотрудника"),
}
SWE_NAMES = {"teng-lin__notebooklm-py-826": "NotebookLM-py № 826",
             "langchain-ai__deepagents-3866": "Deep Agents № 3866"}
TOKENS = (("input_tokens_total", "input_counters_available", "Вход с кешем, млн токенов", 1_000_000, 2),
          ("output_tokens_recorded", "usage_complete", "Выход, тыс. токенов", 1_000, 1))
WORK = (("duration_s", "Время агента, мин", 60), ("model_requests", "Запросы к модели, шт.", 1))
ARTIFACTS = ("shell-results", "case-tokens", "time-and-requests")
REQUIRED_FIELDS = frozenset((*report.hosted.IDENTITY, "cohort", "outcome", "attempt_id", "archive_verified",
                            "review_verified", "image_match", "timing_mode",
                            *(key for pair in TOKENS for key in pair[:2]), *(field for field, *_ in WORK)))


def sha_bytes(data):
    return hashlib.sha256(data).hexdigest()


def metric(rows, field, complete=None, *, spread=False):
    values = []
    for row in rows:
        value = row.get(field)
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value < 0):
            raise ValueError(f"Invalid {field} in the audited measurements")
        if value is not None and (complete is None or row.get(complete) is True):
            values.append(value)
    result = {"n": len(rows), "measured": len(values), "median": median(values) if values else None}
    if spread:
        if len(values) >= 2:
            q1, _, q3 = quantiles(values, n=4, method="inclusive")
        else:
            q1 = q3 = None
        result.update(q1=q1, q3=q3)
    return result


def accepted(row):
    return (row.get("outcome") in report.FINAL and row.get("archive_verified") is True
            and row.get("review_verified") is True and row.get("image_match") is True
            and isinstance(row.get("attempt_id"), str) and bool(row["attempt_id"]))


def snapshot(source):
    source = Path(source)
    summary_bytes = (source / "summary.json").read_bytes()
    summary = json.loads(summary_bytes)
    if summary.get("practice_complete") is not True or summary.get("practice", {}).get("evaluated") != 300:
        raise ValueError("Финальная галерея доступна после подтверждения всех 300 практических условий.")
    table_bytes = (source / "measurements.csv").read_bytes()
    table_sha = sha_bytes(table_bytes)
    provenance = summary["provenance"]
    if provenance.get("measurements_sha256") != table_sha:
        raise ValueError("Контрольная сумма measurements.csv не совпадает с итоговой сводкой.")
    expected = set(report.universe(historical=True) + report.universe())
    rows = {}
    reader = csv.DictReader(io.StringIO(table_bytes.decode("utf-8"), newline=""))
    if not REQUIRED_FIELDS.issubset(reader.fieldnames or []) or len(set(reader.fieldnames)) != len(reader.fieldnames):
        raise ValueError("В CSV отсутствуют обязательные столбцы или повторяются заголовки.")
    for raw in reader:
        row = {field: report.scalar(raw[field]) for field in report.CSV_COLUMNS if field in raw}
        identity = report.hosted.key(row)
        if identity not in expected or identity in rows:
            raise ValueError("Неожиданное или повторное условие в итоговом CSV.")
        cohort = "historical" if row["repeat"] <= (1 if row["family"] == "swe" else 2) else "additional"
        if row.get("cohort") != cohort:
            raise ValueError("Когорта в CSV не соответствует зафиксированному повтору.")
        rows[identity] = row
    if set(rows) != expected:
        raise ValueError("Итоговый CSV должен содержать 300 практических и 36 SWE-условий.")
    practice = [row for row in rows.values() if row["family"] != "swe"]
    swe = [row for row in rows.values() if row["family"] == "swe"]
    if not all(map(accepted, practice)) or len({r["attempt_id"] for r in practice}) != 300:
        raise ValueError("Каждому практическому условию нужны уникальный архив и подтверждённая оценка.")
    if any(row.get("assisted") is True and (row.get("outcome") != "failed" or row.get("functional_outcome") != "passed"
                                           or row.get("autonomous_completion") is not False) for row in practice):
        raise ValueError("Оценка самостоятельности в сеансе с помощью расходится с функциональной оценкой.")
    # Recompute the published counts per model, case and harness. The CSV digest
    # protects the whole snapshot; this assertion catches inconsistent aggregation.
    for name, group in (("practice", practice), ("swe", swe)):
        calculated = report.panel(group)
        reference = summary[name]
        if (any(calculated[k] != reference[k] for k in ("planned", "evaluated", "paired_evaluated"))
                or any(calculated["models"][model]["outcomes"] != reference["models"][model]["outcomes"]
                       for model in report.MODELS)):
            raise ValueError(f"Сводка и CSV расходятся по условиям {name}.")
        fields = ("family", "case_id", "agent", "model")
        def conditions(panel):
            return {tuple(r[k] for k in fields): (r["planned"], r["evaluated"], r["outcomes"])
                    for r in panel["conditions"]}
        if conditions(calculated) != conditions(reference):
            raise ValueError(f"Сводка и CSV расходятся по задачам или оболочкам {name}.")
    by_case, by_shell, by_cell = defaultdict(list), defaultdict(list), defaultdict(list)
    for row in practice:
        case, shell, model = (row[k] for k in ("case_id", "agent", "model"))
        by_case[case, model].append(row)
        by_shell[shell, model].append(row)
        by_cell[case, shell, model].append(row)
    quality, tokens, work = {}, {}, {}
    for case in CASES:
        quality[case] = {shell: {model: count(by_cell[case, shell, model]) for model in report.MODELS} for shell in report.AGENTS}
        tokens[case] = {model: {key: metric(by_case[case, model], key, complete) for key, complete, *_ in TOKENS}
                        for model in report.MODELS}
    for shell in report.AGENTS:
        work[shell] = {model: {key: metric(by_shell[shell, model], key, spread=True) for key, *_ in WORK}
                       for model in report.MODELS}
    swe_complete = all(map(accepted, swe)) and len({r["attempt_id"] for r in [*practice, *swe]}) == 336
    swe_complete &= not bool(summary.get("issues") or summary.get("warnings"))
    swe_table = {case: {model: count([row for row in swe if row["case_id"] == case and row["model"] == model])
                       for model in report.MODELS} for case in report.SWE_CASES} if swe_complete else None
    assisted = [{key: row.get(key) for key in ("model", "case_id", "agent", "repeat", "outcome", "functional_outcome",
                                               "autonomous_completion", "duration_s", "model_requests", "input_tokens_total", "output_tokens_recorded")}
                for row in practice if row.get("assisted") is True]
    return {"schema_version": 1, "sources_sha256": {"measurements.csv": table_sha, "summary.json": sha_bytes(summary_bytes)},
            "report_provenance": provenance, "quality": quality, "tokens": tokens, "work": work, "swe": swe_table,
            "assisted": assisted,
            "timing_modes": dict(Counter(row.get("timing_mode") or "unknown" for row in practice)),
            "units": {"quality": "accepted attempts", "input_tokens_total": "tokens incl. cache", "output_tokens_recorded": "tokens",
                      "duration_s": "seconds", "model_requests": "requests"},
            "aggregation": {"quality": "passed of 10 per task/model/harness", "tokens": "median over complete API counters, 30 conditions per task/model",
                            "work": "median and inclusive Q1/Q3 over 50 conditions per model/harness",
                            "swe": "passed of nine per task/model, all 36 independently evaluated", "exclude": "technical episodes and optional rounds"}}


def count(rows):
    return {"passed": sum(row["outcome"] == "passed" for row in rows), "n": len(rows)}


def quality_chart(data, cases=CASES, *, edges=(64, 305, 540, 738, 936, 1134, 1332, 1536)):
    if len(edges) != len(cases) + 3:
        raise ValueError("The quality grid needs a column for each case, model and harness.")
    top, header, pitch = 103, 87, 67
    start = top + header
    bottom = start + pitch * len(report.MODELS) * len(report.AGENTS)
    desc = []
    for model in report.MODELS:
        for shell in report.AGENTS:
            desc.append(f"{style.MODELS[model]}, {report.AGENT_NAMES[shell]}: " + ", ".join(
                f"{' '.join(label)} {data['quality'][case][shell][model]['passed']} из {data['quality'][case][shell][model]['n']}"
                for case, label in cases.items()))
    chart = style.svg(bottom + 52, "Какие задачи решены в каждой оболочке", ". ".join(desc),
                      "Практические задачи · самостоятельные решения из 10", legend=False)
    def background(x, y, width, height, color):
        chart.o.append(f'<rect x="{x}" y="{y}" width="{width}" height="{height}" fill="{style.COLORS[color]}"/>')
    background(edges[0], top, edges[-1] - edges[0], header, "pale_blue")
    for i, words in enumerate((("Модель",), ("Оболочка",), *cases.values())):
        x = (edges[i] + edges[i + 1]) / 2 if i >= 2 else edges[i] + 15
        for j, word in enumerate(words):
            y = top + header / 2 + 11 + (j - (len(words) - 1) / 2) * 32
            chart.text(x, y, word, 30, "blue", "middle" if i >= 2 else "start", role="column")
    for i, model in enumerate(report.MODELS):
        group = start + i * len(report.AGENTS) * pitch
        label = ("GigaChat 4", "708B") if i == 0 else ("DeepSeek V4.1", "Flash 1017")
        chart.label(edges[0] + 15, group + len(report.AGENTS) * pitch / 2, label, 33)
        for j, shell in enumerate(report.AGENTS):
            y = group + j * pitch
            chart.text(edges[1] + 15, y + pitch / 2 + 11, report.AGENT_NAMES[shell], 30, role="shell")
            for col, case in enumerate(cases, 2):
                cell = data["quality"][case][shell][model]
                passed, n = cell["passed"], cell["n"]
                background(edges[col], y, edges[col+1] - edges[col], pitch,
                           "pale_green" if passed == n else "pale_yellow" if passed else "pale_gray")
                chart.o.append(f'<g data-case="{case}" data-model="{model}" data-agent="{shell}" data-passed="{passed}" data-total="{n}">')
                chart.text((edges[col] + edges[col+1]) / 2, y + pitch / 2 + 11, f"{passed}/{n}", 34, anchor="middle", role="cell")
                chart.o.append("</g>")
    for x in edges:
        chart.line(x, top, x, bottom, "ink", 1.5)
    for i in range(len(report.MODELS) * len(report.AGENTS) + 1):
        wide = i % len(report.AGENTS) == 0
        chart.line(edges[0 if wide else 1], start+i*pitch, edges[-1], start+i*pitch, "ink" if wide else "muted", 1.5)
    chart.line(edges[0], top, edges[-1], top, "ink", 1.8)
    return chart


def token_chart(data, cases=CASES):
    first, pitch, bottom = 190, 96, 190 + 96 * (len(cases) - 1) + 77
    desc = [f"{' '.join(words)}, {style.MODELS[model]}, {title}: {stat['median']} в исходных единицах, "
            f"охват {stat['measured']} из {stat['n']}" for case, words in cases.items() for model in report.MODELS
            for field, _, title, *_ in TOKENS for stat in (data['tokens'][case][model][field],)]
    chart = style.svg(bottom + 90, "Токены по практическим задачам", ". ".join(desc),
                      "Медианы · охват из 30 попыток на модель и задачу")
    for col, ((field, _, title, divisor, digits), x) in enumerate(zip(TOKENS, (350, 970), strict=True)):
        width, rail = 390, x + 401
        peak = max((value / divisor for case in cases for model in report.MODELS
                    if (value := data["tokens"][case][model][field]["median"]) is not None), default=0)
        scale = style.ticks(peak)
        chart.text(x + width / 2, 139, title, 35, "blue", "middle", role="panel")
        style.axis(chart, x, width, 164, bottom, scale)
        for index, (case, words) in enumerate(cases.items()):
            y = first + index * pitch
            if col == 0:
                chart.label(64, y + 31, words, 33)
            for j, model in enumerate(report.MODELS):
                yy = y + j * 35
                stat = data["tokens"][case][model][field]
                value = None if stat["median"] is None else stat["median"] / divisor
                if value is not None and value > 0:
                    chart.bar(x, yy, width * value / scale[-1], 28, style.FILLS[model],
                              f"{field}/{case}/{model}", value, scale[-1], width)
                label = "—" if value is None else fmt(value, digits)
                chart.text(rail, yy + 24, f"{label} ({stat['measured']}/{stat['n']})", 28, style.INKS[model], role="value")
    return chart


def work_chart(data, *, group_size=50):
    desc = [f"{report.AGENT_NAMES[shell]}, {style.MODELS[model]}, {field}: медиана {stat['median']}, "
            f"квартили {stat['q1']} и {stat['q3']}, охват {stat['measured']} из {stat['n']}"
            for shell in report.AGENTS for model in report.MODELS for field, *_ in WORK
            for stat in (data['work'][shell][model][field],)]
    chart = style.svg(670, "Время и обращения к модели", ". ".join(desc),
                      f"{group_size} попыток на модель и оболочку · медиана и Q1–Q3")
    for col, ((field, title, divisor), x) in enumerate(zip(WORK, (350, 970), strict=True)):
        width, rail = 390, x + 401
        peak = max((value / divisor for shell in report.AGENTS for model in report.MODELS
                    if (value := (data['work'][shell][model][field]['q3']
                                  or data['work'][shell][model][field]['median'])) is not None), default=0)
        scale = style.ticks(peak)
        chart.text(x + width / 2, 139, title, 35, "blue", "middle", role="panel")
        style.axis(chart, x, width, 164, 578, scale)
        for i, shell in enumerate(report.AGENTS):
            center = 233 + i * 139
            if col == 0:
                chart.label(64, center, [report.AGENT_NAMES[shell]], 33)
            for j, model in enumerate(report.MODELS):
                y = center + (j - .5) * 63
                stat = data['work'][shell][model][field]
                chart.line(x, y, x + width, y, "grid", 1.2, "4 6")
                if stat["median"] is not None:
                    def locate(number):
                        return x + width * (number / divisor) / scale[-1]
                    center_x = locate(stat["median"])
                    color = style.INKS[model]
                    chart.o.append(f'<g data-field="{field}" data-agent="{shell}" data-model="{model}" '
                                   f'data-q1="{stat["q1"]}" data-median="{stat["median"]}" data-q3="{stat["q3"]}">')
                    if stat["q1"] is not None:
                        lo, hi = locate(stat["q1"]), locate(stat["q3"])
                        chart.line(lo, y, hi, y, color, 7)
                        chart.line(lo, y - 9, lo, y + 9, color, 2)
                        chart.line(hi, y - 9, hi, y + 9, color, 2)
                    chart.o.append(f'<circle cx="{center_x:.8f}" cy="{y:.8f}" r="7" fill="{style.COLORS[color]}" '
                                   f'stroke="{style.COLORS["paper"]}" stroke-width="2"/></g>')
                label = "—" if stat["median"] is None else fmt(stat["median"] / divisor, 1)
                if stat["measured"] != stat["n"]:
                    label += f" ({stat['measured']}/{stat['n']})"
                chart.text(rail, y + 10, label, 30, style.INKS[model], role="median")
    return chart


def markdown(data):
    top = {(model, shell): sum(data["quality"][case][shell][model]["passed"] for case in CASES)
           for model in report.MODELS for shell in report.AGENTS}
    high = max(top.values())
    leaders = [f"{style.MODELS[model]} в {report.AGENT_NAMES[shell]}" for (model, shell), value in top.items() if value == high]
    quality_note = (f"Больше всего успешных попыток у {leaders[0]} — {high} из 50." if len(leaders) == 1 else
                    f"Наибольший результат — {high} из 50, его показали {len(leaders)} сочетаний модели и оболочки.")
    input_rows = [(case, model, series["input_tokens_total"]["median"]) for case, group in data["tokens"].items()
                  for model, series in group.items() if series["input_tokens_total"]["median"] is not None]
    if input_rows:
        case, model, largest = max(input_rows, key=lambda row: row[2])
        if sum(value == largest for _, _, value in input_rows) == 1:
            token_note = f"Наибольший медианный вход — {fmt(largest / 1_000_000, 2)} млн токенов у {style.MODELS[model]}, «{' '.join(CASES[case])}»."
        else:
            token_note = f"Наибольший медианный вход — {fmt(largest / 1_000_000, 2)} млн токенов, он совпал у нескольких групп."
    else:
        token_note = "Полные входные счётчики отсутствуют."
    durations = [(shell, model, series["duration_s"]["median"]) for shell, group in data["work"].items()
                 for model, series in group.items() if series["duration_s"]["median"] is not None]
    if durations:
        shell, model, shortest = min(durations, key=lambda row: row[2])
        if sum(value == shortest for _, _, value in durations) == 1:
            work_note = f"Самая короткая медиана — {fmt(shortest / 60, 1)} мин у {style.MODELS[model]} в {report.AGENT_NAMES[shell]}."
        else:
            work_note = f"Самая короткая медиана — {fmt(shortest / 60, 1)} мин, её показали несколько групп."
    else:
        work_note = "Длительность работы агента не зафиксирована."
    assistance = data.get("assisted", [])
    assistance_note = (f"Сеансов с внешней помощью — {len(assistance)}. В качество самостоятельной работы они входят как неуспех, "
                       "медианы затрат учитывают полные сеансы с вмешательством. Отдельные показатели находятся в исходном отчёте."
                       if assistance else "")
    text = ["# GigaChat и DeepSeek в агентских оболочках", "",
            "Пять практических задач, две модели, три оболочки и десять повторов в каждом условии. Всего 300 проверенных попыток. "
            "В основу графиков входят повторы № 1–10. [Расчёт и происхождение данных](plot-data.json) · [SHA256](sha256.json)", "",
            "## Какие задачи прошли проверку", "", "![Результаты по задачам и оболочкам](shell-results.png)", "",
            "В каждой ячейке число успешно выполненных самостоятельных попыток из десяти. Для BI учитываются сверка и записка, для истории заявок — тесты, "
            f"для панели сотрудника — функциональность. {quality_note} [SVG](shell-results.svg)", "",
            "## Сколько токенов заняла задача", "", "![Медианы токенов по практическим задачам](case-tokens.png)", "",
            "Вход показан в миллионах токенов с кешем, выход — в тысячах. В скобках указано число попыток с полными счётчиками."
            " Вход суммируется по всем запросам, включая повторную отправку истории. Для Cloud.ru при отсутствии отдельного счётчика кеша "
            f"учитывается объявленный вход. У моделей разные токенизаторы. {token_note} [SVG](case-tokens.svg)", "",
            "## Сколько времени и запросов потребовалось", "", "![Время агента и запросы к модели](time-and-requests.png)", "",
            "Точка показывает медиану, отрезок — диапазон от первого до третьего квартиля. В каждом ряду по 50 попыток одной модели в одной "
            "оболочке. Время в минутах включает работу инструментов и ожидание API. Число запросов измерено за всю попытку. "
            f"Параллельность менялась по ходу серии. {work_note} [SVG](time-and-requests.svg)", ""]
    if assistance_note:
        text += [assistance_note, ""]
    if data["swe"] is not None:
        text += ["## Две задачи SWE-rebench", "", "Обе модели работали в OpenCode по прежним постановкам. "
                 "В каждой ячейке число решений, принятых официальной проверкой, из девяти попыток.", "",
                 f"| Задача | {style.MODELS[report.MODELS[0]]} | {style.MODELS[report.MODELS[1]]} |", "| --- | ---: | ---: |"]
        for case, group in data["swe"].items():
            values = [f"{group[model]['passed']}/{group[model]['n']}" for model in report.MODELS]
            text.append(f"| {SWE_NAMES[case]} | {' | '.join(values)} |")
        text.append("")
    return "\n".join(text)


def build(source, output):
    source, output = Path(source).resolve(), Path(output).resolve()
    if output.is_relative_to(report.BASELINE.resolve()) or output.is_relative_to(source) or source.is_relative_to(output):
        raise ValueError("Выберите отдельный каталог финальной галереи.")
    data = snapshot(source)
    style.enable_font()
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".practice-figures-", dir=output.parent) as temp:
        stage = Path(temp)
        for name, figure in zip(ARTIFACTS, (quality_chart, token_chart, work_chart), strict=True):
            style.write_figure(figure(data), stage / name)
        (stage / "plot-data.json").write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        (stage / "README.md").write_text(markdown(data), encoding="utf-8")
        files = sorted(stage.iterdir())
        hashes = {path.name: style.sha(path) for path in files}
        manifest = stage / "sha256.json"
        manifest.write_text(json.dumps({"sources": data["sources_sha256"], "outputs": hashes}, indent=2) + "\n", encoding="utf-8")
        output.mkdir(exist_ok=True)
        for path in [*files, manifest]:
            path.replace(output / path.name)
    return hashes


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path, help="Directory containing the verified practice_report snapshot")
    parser.add_argument("output", type=Path, help="Separate destination for final practice figures")
    args = parser.parse_args()
    try:
        build(args.report, args.output)
    except ValueError as exc:
        parser.exit(1, str(exc) + "\n")
