# GigaChat 4 708B и DeepSeek V4.1 Flash: сравнение в Pi, OpenCode и DeepSeek Harness

Сравнение двух моделей в трёх агентских оболочках на четырёх практических
задачах. По десять повторов на каждую связку: 2 модели × 3 оболочки × 4 задачи
× 10 = **240 прогонов**. Оценка - прошла ли попытка приёмку целиком.

[Статья на Хабре](https://habr.com/ru/articles/1119324/).

## Результаты

| Задача | GigaChat 708B | DeepSeek V4.1 Flash |
|---|---:|---:|
| Ошибка в BI-отчёте | 23/30 | 29/30 |
| Реальное снижение поступлений | 26/30 | 30/30 |
| Незакрытый ноябрь | 13/30 | 11/30 |
| История изменений в API | 23/30 | 30/30 |
| **Всего** | **85/120 (70,8%)** | **100/120 (83,3%)** |

В полной серии было пять задач и 300 прогонов. В статью вошли четыре; пятая,
панель сотрудника, осталась за рамками. По полной серии GigaChat сдал
109/150 (72,7%), DeepSeek - 130/150 (86,7%).

## Что внутри

- `publications/gigachat-4-comparison/article.md` - текст статьи.
- `publications/gigachat-4-comparison/evidence/` - 240 измерений и подсчёт
  вызовов инструментов.
- `publications/gigachat-4-comparison/graphics/final/` - иллюстрации статьи.
- `experiments/gigachat-708b/` - исполнитель серии, шлюз моделей, задачи BI,
  проверки, результаты и графики.
- `experiments/gigachat-bi/` - стенд Superset, песочница OpenSandbox, задачи
  backend и frontend, проверка SWE-rebench.

## Условия

- GigaChat 4 708B-A41B через Cloud.ru Foundation Models,
  `GigaChat/GigaChat-4-708B-A41`.
- DeepSeek V4.1 Flash 1017 через OpenCode Go, `deepseek-v4.1-flash`.
- Оболочки: Pi 1.8.0, OpenCode 2.4.5, DeepSeek Harness 0.2.2-rc.5.
- Рассуждение включено, температура 0,6, top_p 0,95, окно 1 000 000 токенов.
- Каждый прогон - чистая песочница OpenSandbox на gVisor и rootless Podman,
  без внешнего интернета. В BI-задачах агент читает PostgreSQL через Superset
  MCP с правами только на чтение.
- Приёмка BI: CSV с 12 числами и записка директору. Приёмка сервиса: тесты
  новой функции и прежнего API.

## Воспроизведение

Нужны Python 3.12, Node.js 22, rootless Podman с gVisor, Superset и доступ
к обеим моделям. Ключи в репозиторий не входят.

```sh
# Оболочки: сборка и проверка зафиксированных версий
cd experiments/gigachat-708b
python3 harnesses/prepare.py --update
python3 harnesses/check.py

# Стенд: Superset и песочница
cd ../gigachat-bi
sh superset/start.sh
sh sandbox/prepare.sh
sh sandbox/start.sh

# План и предварительная проверка серии
cd ../gigachat-708b
python3 practice_ten.py plan
python3 practice_ten.py preflight
python3 practice_ten.py practice
python3 practice_report.py .work/practice-ten
```

Полный прогон платный и требует квоты провайдеров. Подробности по отдельным
этапам - в `experiments/gigachat-708b/README.md`,
`experiments/gigachat-bi/superset/README.md` и
`experiments/gigachat-bi/sandbox/README.md`.

## Данные и приватность

BI-данные синтетические: заказы, платежи, возвраты и журнал загрузки.
Настоящих клиентских данных в репозитории нет.

Не опубликованы:

- сырые сессии агентов и журналы шлюза объёмом около 1,7 ГБ;
- ключи API, локальные настройки и адреса внутренних сервисов;
- история приватного репозитория Studio.

В `episodes.csv` абсолютные пути к сессиям заменены на `sessions/...`. Скрипт
`evidence/count-tool-calls.py` рассчитан на локальный каталог `.work/attempts`;
готовый результат подсчёта лежит рядом в `evidence/tool-calls.json`.

## Ограничения

- Четыре задачи не покрывают все сценарии агентской работы.
- Время включает ожидание API и очередь на шлюзе, а не чистую скорость модели.
- Оболочки считают вызовы инструментов по-разному; это влияет на сравнение
  числа действий.
- Cloud.ru ограничивал поток: 218 ответов 429 на 3 318 обращений. Шлюз
  повторял запросы через 30, 60 и 120 секунд и отправлял их по одному.

## Лицензия

Лицензия не выбрана. Перед публикацией нужно добавить LICENSE.
