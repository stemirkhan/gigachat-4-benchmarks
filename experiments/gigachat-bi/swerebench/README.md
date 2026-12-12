# SWE-rebench в общей аренде

Для сравнения GigaChat4-37B-A4B и Qwen3.6-35B-A3B подготовлены три задачи из официального July 2026 набора на 111 задач. Runner поддерживает Pi, OpenCode, DeepSeek Harness, Hermes и Goose. В текущей сокращённой серии используется первая замороженная задача `teng-lin__notebooklm-py-826` в Pi и OpenCode. Получается 4 попытки — 2 модели × 2 оболочки × 1 задача. Для SWE закреплён один запуск связки с включённым reasoning.

SWE-rebench запускается после практических задач обеих моделей. На одну агентскую попытку сохраняется официальный предел 3 000 секунд. Подготовка песочницы и последующая проверка патча учитываются отдельно. Тесты можно выполнить на локальном CPU после завершения GPU-аренды.

## Зафиксированный источник

Набор `ibragim-badertdinov/swe-rebench-07-2026` опубликован в Harbor Hub. Закреплены версия `4.0.0`, revision `5` и content hash `727f5d0a77a15bb4dc30b9919ff47ec0a99a932aab297bea0727537953554d6d`. В нём 111 задач. Старшая версия на момент подготовки опубликована 16 ноября 2026 года. Реестр и SHA256 каждого архива записаны в [selection.json](selection.json).

Исполняемый проверяющий код взят непосредственно из официального task package — `tests/test.sh`, `tests/config.json`, `tests/swan_log_parsers.py`. Официальный oracle находится в `solution/solve.sh`. Пакеты используют схему Harbor 1.3. Для контракта источника закреплены Harbor `0.27.0`, commit `cf4bd0043f4e3a91847edf1b799343caf74cf182`, SDK `harbor-framework-client==0.3.0` и API `2026-09-10.preview`. Наш `evaluate.py` запускает этот проверяющий код в исходном Docker-образе.

[Официальная страница издателя](https://hub.harborframework.com/datasets/ibragim-badertdinov) · [Карточка Nebius с указанием July-пакета](https://huggingface.co/datasets/nebius/SWE-rebench-leaderboard) · [Harbor](https://github.com/harbor-framework/harbor/tree/cf4bd0043f4e3a91847edf1b799343caf74cf182)

## Выбор задач

До чтения oracle и содержимого тестов был объявлен технический Python cohort из 12 репозиториев. Для кандидатов проверены публичный Docker digest, Linux/amd64, `PYTHON_VERSION` в конфигурации image, наличие официальных verifier/oracle и размер сжатых слоёв до 1 GiB.

Порядок задаёт возрастающий SHA256 строки `gigachat-swerebench-july2026-v1\n` с добавленным `instance_id`. Берётся одна задача на репозиторий. Первая тройка заморожена до прогонов моделей. Если пустой патч не даёт ожидаемый провал или oracle не проходит, фиксируются результаты и до запуска моделей берётся следующий подходящий репозиторий в той же очереди. Выбор модели и её ответы на замены не влияют.

| Instance ID | Репозиторий в контейнере | Сжатый image | Официальные контроли |
| --- | --- | ---: | --- |
| `teng-lin__notebooklm-py-826` | `/notebooklm-py` | 326 MiB | baseline 11 passed / 2 failed, oracle 13 passed |
| `langchain-ai__deepagents-3866` | `/deepagents` | 447 MiB | baseline 1 passed / 2 failed, oracle 3 passed |
| `HKUDS__nanobot-4274` | `/nanobot` | 461 MiB | baseline 137 passed / 11 failed, oracle 148 passed |

Все образы уже проверены локально. Во всех baseline сохранились `PASS_TO_PASS`, каждый oracle дал `reward=1`. Проверки выполнены последовательно с 1 CPU, 4 GiB памяти и отключённой сетью. Все зависимости уже находились в image. В исходных образах отсутствовали `/tests`, `/solution`, Git remotes и лишние refs. [Контроли](validation.json)

Это техническая выборка трёх Python-проектов. Текущая серия ограничена первой задачей. В статье результат показывается по каждой фактически выполненной связке с сохранением ошибок и таймаутов. Одна задача позволяет сравнить поведение на этом примере; обобщать результат на весь SWE-rebench нельзя.

## Подготовка и оценка

Из папки `experiments/gigachat-bi` выполнить:

```sh
python3 swerebench/prepare.py
python3 swerebench/preflight.py --pull-images --output .work/swerebench/new-controls
python3 swerebench/run.py build-images
```

`prepare.py` проверяет фиксированный content hash и SHA256 архивов. Полные task packages скачиваются в host-only `.work/swerebench/tasks`. В `agent-material/<ID>` копируется только `instruction.md`. Репозиторий с установленными зависимостями уже существует в image на `base_commit`. Каталоги `tests` и `solution`, а также `tests/config.json` в рабочую среду агента не передаются. Нативные сессии сохраняет общий runner.

`run.py build-images` создаёт по одному общему образу со всеми пятью CLI для каждой задачи. Он использует закреплённый официальный образ и инструменты из общей агентской сборки, работает без сети и записывает ID исходного и итогового образов. Исходный Python 3.13 и зависимости проектов сохраняются. Для готового окружения Hermes добавлен отдельный Python 3.14. Версии CLI проверяются от пользователя `analyst` без сети. Отдельно сверяются версия, путь и SHA256 исполняемого файла исходного Python, чистота репозитория и отсутствие файлов оценщика. Проверка установки CLI не подтверждает качество ответов модели.

Пример запуска одной оболочки на выбранной задаче

```sh
python3 swerebench/run.py smoke --agent pi --reasoning on \
  --instance-id teng-lin__notebooklm-py-826
python3 swerebench/run.py live --agent pi --model gigachat --reasoning on \
  --instance-id teng-lin__notebooklm-py-826 \
  --deadline 2026-11-30T20:00:00+03:00
```

Живая команда требует действующую аренду и её фактический срок окончания. Общий batch запускает выбранные оболочки последовательно. `--agent` принимает `pi`, `opencode`, `dsh`, `hermes`, `goose`; для старого одиночного вызова сохранён OpenCode по умолчанию. MCP Superset для SWE отключён. Каждая попытка получает свежую песочницу с одним CPU и 4 GiB памяти и сохраняет исходный prompt, настройки, stdout/stderr, запросы модели, расход токенов, финальный ответ, нативную сессию и проверенный `model.patch`. Модель, оболочка, reasoning и номер повтора записываются в настройки и результат. При таймауте раннер также пытается сохранить патч и сессию до удаления песочницы.

После работы агента нужно получить unified diff относительно закреплённого `base_commit`, включая новые файлы. Для этого можно добавить изменения в индекс временного репозитория и сохранить `git diff --cached <base_commit>`. Затем выполнить:

```sh
python3 swerebench/evaluate.py \
  --instance teng-lin__notebooklm-py-826 \
  --patch path/to/model.patch \
  --output .work/swerebench/evaluation/new-attempt
```

Оценщик создаёт свежий контейнер из исходного image с закреплённым digest, проверяет `base_commit`, вносит патч, затем копирует скрытый verifier и запускает официальный `tests/test.sh`. В новый каталог сохраняются `evaluation.json`, `report.json`, `reward.txt` и `stdout.log`. Повторное использование каталога запрещено. `status=evaluated` содержит фактический `resolved`. Неприменимый патч получает `status=invalid_patch` и `resolved=false`. Технический сбой получает `status=environment_error`.

Для контрольных прогонов предусмотрены `--control baseline` и `--control oracle`. Флаг `--patch` с ними взаимоисключающий. Официальные имена тестов и команды в `selection.json` нужны проверяющему процессу. В агентский prompt передаётся только публичное описание задачи.
