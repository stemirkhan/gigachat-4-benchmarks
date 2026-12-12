"""Build the figure gallery from an audited series, in the NER article's Neucha style."""

import argparse
import ctypes
from ctypes.util import find_library
from dataclasses import dataclass
import html
import json
import math
import os
from pathlib import Path
import runpy
import shutil
import tempfile
import zipfile

from chart_data import BI_CHECKS, CASES, DEEPSEEK, GIGA, MODELS, PRACTICE, SHELLS, fmt, sha, snapshot
from chart_gallery import gallery


STUDIO = Path(__file__).resolve().parents[2]
STYLE_SOURCE = STUDIO / "publications/pii-ner-finetuning/graphics/source/build-charts-sketch.py"
# Import the approved chart primitives without running that publication's builder.
style = runpy.run_path(str(STYLE_SOURCE))
SVG, COLORS, FONT = style["SVG"], style["C"], style["FONT"]
FILLS = {GIGA: "pale_blue", DEEPSEEK: "pale_yellow"}
INKS = {GIGA: "blue", DEEPSEEK: "amber"}
CASE_LABELS = {key: ("BI · " + label if key.startswith("case-") else label) for key, label in CASES.items()}


def svg(height, title, description, context, *, legend=True):
    chart = SVG(1600, height, title, description)
    # Embed the font license in each editable SVG so it travels with the font.
    chart.o.append("<metadata>" + html.escape((FONT / "OFL.txt").read_text()) + "</metadata>")
    chart.text(64, 72, context, 31, "muted")
    if legend:
        for x, model in zip((824, 1172), MODELS):
            chart.legend_swatch(x, 46, FILLS[model], MODELS[model])
    return chart


def ticks(peak):
    if peak == 0:
        return [0, 1]
    near = peak / 4
    power = 10 ** math.floor(math.log10(near))
    step = min((m * power for m in (1, 2, 2.5, 5, 10)), key=lambda s: abs(s - near))
    return [step * i for i in range(math.ceil(peak / step) + 1)]


def axis(chart, x, width, top, bottom, scale):
    for tick in scale:
        pos = x + width * tick / scale[-1]
        chart.line(pos, top, pos, bottom, "grid", 1.4)
        chart.text(pos, bottom + 45, fmt(tick, 2), 28, "muted", "middle", role="axis")
    chart.line(x, top, x, bottom, "ink", 1.8)


@dataclass
class Panel:
    heading: str
    scale: list
    # Row key -> model ID -> (value in plotted units, formatted direct label).
    values: dict


def paired_bars(title, context, labels, panels, *, divide_swe=False):
    first, pitch, bar_height = 191, 92, 26
    bottom = first + pitch * (len(labels) - 1) + 74
    desc = [title, context]
    for panel in panels:
        for key, label in labels.items():
            values = panel.values[key]
            desc.append(label + ", " + panel.heading + " — " + ", ".join(
                f"{MODELS[m]} {values[m][1]}" for m in MODELS))
    chart = svg(bottom + 89, title, ". ".join(desc), context)
    locations = {1: [(425, 946)], 2: [(365, 462), (1000, 444)],
                 3: [(365, 275), (785, 275), (1205, 275)]}[len(panels)]
    for panel, (x, width) in zip(panels, locations, strict=True):
        chart.text(x + width / 2, 139, panel.heading, 36, "blue", "middle", role="panel")
        axis(chart, x, width, 166, bottom, panel.scale)
    for row_idx, (key, label) in enumerate(labels.items()):
        y = first + row_idx * pitch
        if key == "swe" and divide_swe:
            chart.line(64, y - 16, 1536, y - 16, "grid", 1.6, "6 7")
        lines = ["BI · Снижение", "поступлений"] if key == "case-02" and len(panels) > 1 else [label]
        chart.label(64, y + 29, lines, 33)
        for panel_idx, (panel, (x, width)) in enumerate(zip(panels, locations, strict=True)):
            for idx, model in enumerate(MODELS):
                value, direct = panel.values[key][model]
                yy = y + idx * 34
                if value is None:
                    chart.text(x + 12, yy + 24, direct, 28, "muted", role="missing")
                    continue
                w = width * value / panel.scale[-1]
                if w > 0:
                    chart.bar(x, yy, w, bar_height, FILLS[model], f"{panel_idx}/{key}/{model}", value, panel.scale[-1], width)
                chart.text(x + w + 11, yy + 24, direct, 29, role="value")
    return chart


def fraction_plot(title, context, labels, counts):
    values = {}
    for key in labels:
        values[key] = {}
        for model in MODELS:
            passed, n = counts[key][model]
            values[key][model] = (100 * passed / n, f"{passed}/{n}")
    return paired_bars(title, context, labels, [Panel("Доля прошедших проверку, %", [0, 25, 50, 75, 100], values)],
                       divide_swe=True)


def quality_chart(data):
    counts = {key: {m: (row["passed"], row["n"]) for m, row in group.items()} for key, group in data["cases"].items()}
    return fraction_plot("Сколько попыток прошло проверку", "Итоговые прогоны · 64 попытки", CASE_LABELS, counts)


def token_value(row, field, divisor, precision):
    stat = row[field]
    value = None if stat["median"] is None else stat["median"] / divisor
    label = "—" if value is None else fmt(value, precision)
    if stat["measured"] != row["n"]:
        label += f" ({stat['measured']}/{row['n']})"
    return value, label


def token_scale(data, field, divisor):
    stats = [row for g in ("cases", "shells") for group in data[g].values() for row in group.values()]
    if field == "input":
        stats.extend(cell for group in data["shells"].values() for row in group.values() for cell in row["cells"].values())
    return ticks(max((row[field]["median"] / divisor for row in stats if row[field]["median"] is not None), default=0))


def tokens_chart(data, group_key):
    by_shell = group_key == "shells"
    labels = SHELLS if by_shell else CASE_LABELS
    title = "Токены по оболочкам" if by_shell else "Токены по задачам"
    context = "Практические задачи · медиана из 10 попыток" if by_shell else "Медианы · 6 прогонов на модель, в SWE — 2"
    panels = []
    for field, heading, divisor, precision in (("input", "Вход с кешем, млн токенов", 1_000_000, 2),
                                                ("output", "Выход, тыс. токенов", 1_000, 1)):
        values = {key: {m: token_value(row, field, divisor, precision) for m, row in group.items()}
                  for key, group in data[group_key].items()}
        panels.append(Panel(heading, token_scale(data, field, divisor), values))
    return paired_bars(title, context, labels, panels, divide_swe=True)


def input_by_shell_and_case(data):
    panels = []
    scale = token_scale(data, "input", 1_000_000)
    for a, name in SHELLS.items():
        group = data["shells"][a]
        values = {case: {m: token_value(group[m]["cells"][case], "input", 1_000_000, 2) for m in MODELS}
                  for case in PRACTICE}
        panels.append(Panel(name, scale, values))
    return paired_bars("Входные токены на одной и той же задаче", "Вход с кешем, млн токенов · медиана двух повторов",
                       {key: CASE_LABELS[key] for key in PRACTICE}, panels)


def shell_results(data):
    headers = [["Модель"], ["Оболочка"], ["Ошибка", "в отчёте"], ["Снижение", "поступлений"], ["Неполный", "месяц"],
               ["История", "заявок"], ["Панель", "заявок"], ["Итого"]]
    edges = [64, 294, 540, 718, 906, 1085, 1253, 1419, 1536]
    top, header_height, pitch = 104, 85, 67
    start = top + header_height
    bottom = start + pitch * len(MODELS) * len(SHELLS)
    desc = ["Успешные попытки из двух повторов в каждом практическом задании"]
    for m in MODELS:
        for a in SHELLS:
            row = data["shells"][a][m]
            desc.append(f"{MODELS[m]}, {SHELLS[a]} — {row['passed']}/{row['n']}")
    chart = svg(bottom + 58, "Какие задачи решены в каждой оболочке", ". ".join(desc),
                "Принятые попытки / всего · по два повтора на каждую задачу", legend=False)
    chart.o.append(f'<rect x="{edges[0]}" y="{top}" width="{edges[-1]-edges[0]}" height="{header_height}" fill="{COLORS["pale_blue"]}"/>')
    for i, words in enumerate(headers):
        x = (edges[i] + edges[i + 1]) / 2 if i >= 2 else edges[i] + 16
        for line, word in enumerate(words):
            y = top + header_height / 2 + 10 + (line - (len(words) - 1) / 2) * 32
            chart.text(x, y, word, 30, "blue", "middle" if i >= 2 else "start", role="column")
    for model_idx, m in enumerate(MODELS):
        group_top = start + model_idx * len(SHELLS) * pitch
        model_lines = ["GigaChat 4", "708B"] if m == GIGA else ["DeepSeek V4.1", "Flash 1017"]
        chart.label(edges[0] + 16, group_top + 1.5 * pitch, model_lines, 34)
        for agent_idx, (a, agent_name) in enumerate(SHELLS.items()):
            y = group_top + agent_idx * pitch
            shell = data["shells"][a][m]
            chart.text(edges[1] + 16, y + pitch / 2 + 11, agent_name, 32, role="shell")
            for j, case in enumerate([*PRACTICE, "total"], start=2):
                cell = shell if case == "total" else shell["cells"][case]
                passed, n = cell["passed"], cell["n"]
                if case != "total":
                    color = "pale_green" if passed == n else "pale_yellow" if passed else "pale_gray"
                    chart.o.append(f'<rect x="{edges[j]}" y="{y}" width="{edges[j+1]-edges[j]}" height="{pitch}" '
                                   f'fill="{COLORS[color]}" opacity="0.8"/>')
                chart.o.append(f'<g data-case="{case}" data-model="{m}" data-agent="{a}" data-passed="{passed}" data-total="{n}">')
                chart.text((edges[j] + edges[j+1])/2, y + pitch/2 + 11, f"{passed}/{n}", 34, anchor="middle", role="cell")
                chart.o.append('</g>')
    for x in edges:
        chart.line(x, top, x, bottom, "ink", 1.5)
    for i in range(len(MODELS) * len(SHELLS) + 1):
        group_edge = i % len(SHELLS) == 0
        chart.line(edges[0] if group_edge else edges[1], start+i*pitch, edges[-1], start+i*pitch,
                   "ink" if group_edge else "muted", 1.8 if group_edge else 1.1)
    chart.line(edges[0], top, edges[-1], top, "ink", 1.8)
    return chart


def swarm_positions(values, x, width, maximum):
    """Stack nearby points vertically while retaining their exact horizontal positions."""
    placed = []
    for value, ident in sorted(values):
        px = x + width * value / maximum
        offset = 0
        while any(abs(prev_x - px) < 14 and prev_y == offset for prev_x, prev_y in placed):
            offset = -offset if offset > 0 else 13 - offset
        placed.append((px, offset))
        yield ident, value, px, offset


def time_requests(data):
    chart = svg(670, "Время и обращения к модели",
                "Каждый кружок — завершённая практическая попытка. Черта и число справа — медиана десяти попыток.",
                "Практические задачи · 10 точек в каждом ряду")
    for column, (key, heading, divisor, digits) in enumerate((("seconds", "Время агента, мин", 60, 1),
                                                              ("requests", "Запросы к модели, шт.", 1, 1))):
        x, width, rail = ((358, 426, 869), (980, 426, 1491))[column]
        scale = ticks(max(r[key]/divisor for group in data["shells"].values() for cell in group.values() for r in cell["runs"]))
        chart.text(x + width / 2, 138, heading, 36, "blue", "middle", role="panel")
        chart.text(rail, 138, "Медиана", 25, "muted", "middle", role="column")
        axis(chart, x, width, 163, 580, scale)
        for i, (a, label) in enumerate(SHELLS.items()):
            row_center = 234 + i*138
            if column == 0:
                chart.label(64, row_center, [label], 33)
            for j, m in enumerate(MODELS):
                row = data["shells"][a][m]
                cy = row_center + (j - 0.5) * 63
                mid = row[key] / divisor
                chart.line(x, cy, x+width, cy, "grid", 1.2, "4 6")
                for ident, value, cx, off in swarm_positions([(run[key]/divisor, run["id"]) for run in row["runs"]], x, width, scale[-1]):
                    chart.o.append(f'<circle cx="{cx:.8f}" cy="{cy+off}" r="6.3" fill="{COLORS[FILLS[m]]}" '
                                   f'stroke="{COLORS[INKS[m]]}" stroke-width="2.1" data-run="{ident}" '
                                   f'data-field="{key}" data-value="{value:.15g}"/>')
                center = x + width * mid / scale[-1]
                chart.line(center, cy-15, center, cy+15, INKS[m], 3.1)
                chart.text(rail, cy+9, fmt(mid, digits), 31, INKS[m], "middle", role="median")
    return chart


def bi_chart(data):
    counts = {k: {m: (data["bi"][m][k], data["bi"][m]["n"]) for m in MODELS} for k in BI_CHECKS}
    return fraction_plot("Какая часть BI-задания прошла проверку", "Три BI-кейса · 18 попыток каждой модели", BI_CHECKS, counts)


def enable_font():
    import gi
    gi.require_version("Pango", "1.0")
    gi.require_version("PangoCairo", "1.0")
    from gi.repository import Pango, PangoCairo

    # librsvg uses the process font map. The same TTF is embedded in the SVG for browsers.
    fontconfig = ctypes.CDLL(find_library("fontconfig") or "libfontconfig.so.1")
    fontconfig.FcConfigGetCurrent.restype = ctypes.c_void_p
    fontconfig.FcConfigAppFontAddFile.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    fontconfig.FcConfigAppFontAddFile.restype = ctypes.c_int
    if not fontconfig.FcConfigAppFontAddFile(fontconfig.FcConfigGetCurrent(), os.fsencode(FONT / "Neucha.ttf")):
        raise RuntimeError("Could not register the article's Neucha font")
    font_map = PangoCairo.FontMap.get_default()
    font_map.changed()
    actual = font_map.load_font(font_map.create_context(), Pango.FontDescription("Neucha 32"))
    if actual is None or actual.describe().get_family() != "Neucha":
        raise RuntimeError("The PNG renderer did not load Neucha")


def write_figure(chart, stem):
    import cairo
    import gi
    gi.require_version("Rsvg", "2.0")
    from gi.repository import Rsvg

    editable, raster = stem.with_suffix(".svg"), stem.with_suffix(".png")
    chart.write(editable)
    viewport = Rsvg.Rectangle()
    viewport.x, viewport.y, viewport.width, viewport.height = 0, 0, chart.w * 2, chart.h * 2
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, int(viewport.width), int(viewport.height))
    Rsvg.Handle.new_from_file(str(editable)).render_document(cairo.Context(surface), viewport)
    surface.write_to_png(str(raster))


def render_gallery(data, stage):
    output = stage / "charts"
    output.mkdir()
    (output / "plot-data.json").write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                                           encoding="utf-8")
    figures = {
        stage / "quality": quality_chart(data),
        output / "shell-results": shell_results(data),
        output / "shell-tokens": tokens_chart(data, "shells"),
        output / "case-tokens": tokens_chart(data, "cases"),
        output / "input-by-shell-and-case": input_by_shell_and_case(data),
        output / "time-and-requests": time_requests(data),
        output / "bi-checks": bi_chart(data),
    }
    for stem, chart in figures.items():
        write_figure(chart, stem)
    shutil.copyfile(FONT / "OFL.txt", output / "Neucha-OFL.txt")
    (output / "README.md").write_text(gallery(data), encoding="utf-8")


def build(directory):
    directory = Path(directory)
    data = snapshot(directory)
    enable_font()
    with tempfile.TemporaryDirectory(prefix=".figures-", dir=directory) as tmp:
        stage = Path(tmp)
        render_gallery(data, stage)
        assets = [f.relative_to(stage) for f in sorted(stage.rglob("*")) if f.is_file()]
        hashes = {**data["sources_sha256"], **{f.as_posix(): sha(stage / f) for f in assets}}
        manifest = "quality-sha256.json"
        (stage / manifest).write_text(json.dumps(hashes, indent=2) + "\n", encoding="utf-8")
        (directory / "charts").mkdir(exist_ok=True)
        for file in [*assets, Path(manifest)]:
            os.replace(stage / file, directory / file)
    return hashes


def write_bundle(target, directory, hashes):
    if target.suffix.lower() != ".zip":
        raise ValueError("The chart bundle must have a .zip extension")
    target.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        staged = Path(tmp) / "figures.zip"
        with zipfile.ZipFile(staged, "w") as archive:
            for name in sorted([*hashes, "quality-sha256.json"]):
                archive.writestr(zipfile.ZipInfo(name), (directory / name).read_bytes(), compress_type=zipfile.ZIP_DEFLATED)
            archive.writestr(zipfile.ZipInfo("README.md"), "# GigaChat и DeepSeek\n\n[Галерея графиков](charts/README.md)\n")
        os.replace(staged, target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--zip", type=Path, help="Also write a portable gallery with all PNGs, SVGs and plot data.")
    args = parser.parse_args()
    files = build(args.directory)
    if args.zip:
        write_bundle(args.zip, args.directory, files)
