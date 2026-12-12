# Иллюстрации статьи о GigaChat 4

Все рисунки сделаны в одном стиле: Neucha, светлая бумага с точками, тонкие
контуры. На сравнениях голубой обозначает GigaChat, светло-жёлтый - DeepSeek.
Редактируемые SVG лежат рядом с PNG.

## Схемы

| Что объясняет рисунок | PNG | SVG |
|---|---|---|
| Выбор экспертов на один токен | [PNG](final/model-experts.png) | [SVG](final/model-experts.svg) |
| Две модели: параметры, слои, контекст и лицензии | [PNG](final/model-compare.png) | [SVG](final/model-compare.svg) |
| Изолированная песочница и доступ к модели и BI | [PNG](final/stand-workbench.png) | [SVG](final/stand-workbench.svg) |

## Результаты четырёх задач

В каждом кейсе сначала идёт таблица приёмки по оболочкам, затем график расхода
с пятью метриками: время, запросы к модели, вызовы инструментов, вход и выход.

| Кейс | Приёмка | Расход |
|---|---|---|
| Завышение в отчёте | [PNG](final/case-01-results.png) · [SVG](final/case-01-results.svg) | [PNG](final/case-01-resources.png) · [SVG](final/case-01-resources.svg) |
| Реальное снижение поступлений | [PNG](final/case-02-results.png) · [SVG](final/case-02-results.svg) | [PNG](final/case-02-resources.png) · [SVG](final/case-02-resources.svg) |
| Незакрытый ноябрь | [PNG](final/case-03-results.png) · [SVG](final/case-03-results.svg) | [PNG](final/case-03-resources.png) · [SVG](final/case-03-resources.svg) |
| История заявок | [PNG](final/ticket-history-results.png) · [SVG](final/ticket-history-results.svg) | [PNG](final/ticket-history-resources.png) · [SVG](final/ticket-history-resources.svg) |

## Сводные рисунки

[Медианы за 240 попыток](final/overall-resources.png) ·
[SVG](final/overall-resources.svg) ·
[Вызовы инструментов по оболочкам](final/tools-by-shell.png) ·
[SVG](final/tools-by-shell.svg) ·
[Сверка CSV в кейсе 3](final/period-csv-outcomes.png) ·
[SVG](final/period-csv-outcomes.svg)

## Данные

Таблицы и графики построены по [240 строкам измерений](../evidence/practice-measurements.csv)
и [подсчёту вызовов инструментов](../evidence/tool-calls.json). Снимок данных
для графиков лежит в [practice-data.json](source/practice-data.json), хеши
иллюстраций - в [practice-sha256.json](source/practice-sha256.json). Скрипты
сборки остались в приватной Studio; готовые PNG и SVG опубликованы.
