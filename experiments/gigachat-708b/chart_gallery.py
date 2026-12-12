"""Russian captions for the figures, calculated from the same plotting snapshot."""

from chart_data import DEEPSEEK, GIGA, SHELLS, fmt


def gallery(data):
    shells, cases = data["shells"], data["cases"]
    bi = data["bi"]
    dsh = shells["dsh"]
    dip = cases["case-02"]
    partial_month = cases["case-03"]
    decline_cells = [shells[a][DEEPSEEK]["cells"]["case-02"]["input"]["median"] for a in SHELLS]

    def accepted(group, model):
        return f"{group[model]['passed']}/{group[model]['n']}"

    def millions(group, model):
        value = group[model]["input"]["median"]
        return fmt(value / 1_000_000, 2) if value is not None else "—"

    figures = [
        ("Токены по оболочкам", "shell-tokens",
         "Медианный расход на один прогон одной модели в каждой оболочке. Шкала входа дана в миллионах, выхода — в тысячах токенов. "
         f"В DeepSeek Harness вход составил {millions(dsh, GIGA)} млн у GigaChat и {millions(dsh, DEEPSEEK)} млн у DeepSeek."),
        ("Результат каждой оболочки", "shell-results",
         "В ячейке указано число принятых результатов из двух повторов. В правой колонке — сумма по пяти заданиям. "
         f"DeepSeek в Pi прошёл {accepted(shells['pi'], DEEPSEEK)} попыток. У GigaChat в Pi получилось "
         f"{accepted(shells['pi'], GIGA)}, в DeepSeek Harness — {accepted(dsh, GIGA)}."),
        ("Время агента и число запросов", "time-and-requests",
         "Каждый кружок — одна практическая попытка. Черта и число справа показывают медиану. "
         f"В DeepSeek Harness медианы у GigaChat составили {fmt(dsh[GIGA]['seconds']/60, 1)} мин и {fmt(dsh[GIGA]['requests'], 1)} запросов, "
         f"у DeepSeek — {fmt(dsh[DEEPSEEK]['seconds']/60, 1)} мин и {fmt(dsh[DEEPSEEK]['requests'], 1)} запросов. "
         "Замер включает работу инструментов, сеть и ожидание у шлюза. Параллельность и режим приёма запросов менялись по ходу серии."),
        ("Токены по задачам", "case-tokens",
         "В каждой практической строке по шесть попыток на модель, в SWE — две задачи в OpenCode. Шкалы те же, что на графике по оболочкам. "
         f"При сверке реального снижения поступлений медианный вход DeepSeek составил {millions(dip, DEEPSEEK)} млн токенов, "
         f"GigaChat — {millions(dip, GIGA)} млн."),
        ("Сколько входных токенов требовала одна и та же задача", "input-by-shell-and-case",
         "В каждом столбце меняется оболочка, в каждой строке обе модели получают один и тот же проект или срез данных. "
         "При проверке реального снижения поступлений медианы входа у DeepSeek во всех трёх оболочках находились "
         f"между {fmt(min(decline_cells)/1_000_000, 2)} и {fmt(max(decline_cells)/1_000_000, 2)} млн токенов."
         if all(v is not None for v in decline_cells) else "Для каждой связки приведена медиана по доступным квитанциям двух повторов."),
        ("Приёмка по задачам", "../quality",
         "Для BI требовались верная сверка в формате шаблона и принятая записка. Для истории заявок проверялись функция и регрессии, "
         "для фронтенда — работа интерфейса в браузере, для SWE — патч на официальных тестах. В BI-кейсе с неполным месяцем "
         f"GigaChat прошёл {accepted(partial_month, GIGA)} попыток, DeepSeek — {accepted(partial_month, DEEPSEEK)}."),
        ("Числа, формат и вывод в BI", "bi-checks",
         "Четыре строки относятся к одним и тем же 18 попыткам каждой модели. В файлах, отклонённых импортом CSV, числа дополнительно "
         f"сверили с эталоном. Все 12 сумм по каналам и итогу верны в {bi[GIGA]['numbers']}/18 ответах GigaChat "
         f"и {bi[DEEPSEEK]['numbers']}/18 ответах DeepSeek. И сверку CSV, и записку прошли соответственно "
         f"{bi[GIGA]['both']}/18 и {bi[DEEPSEEK]['both']}/18."),
    ]
    text = [
        "# GigaChat и DeepSeek в агентских оболочках", "",
        "Каждая модель дважды выполнила пять практических заданий в Pi, OpenCode и DeepSeek Harness. Получилось по десять "
        "попыток на связку модели с оболочкой. Учтены и удачные, и неудачные ответы. Два задания SWE-rebench на модель проходили "
        "только в OpenCode и входят в сравнение по задачам. [Исходные 64 измерения](../measurements.csv) · [Числа для графиков](plot-data.json)", "",
        "Совокупный вход за попытку включает кеш и всю историю, которую оболочка заново отправляла на следующих шагах. "
        f"У Cloud.ru в {data['cache_breakdown_omitted'][GIGA]} из {data['included_requests'][GIGA]} итоговых квитанций отсутствовала детализация кеша. "
        "Для этих запросов в сумму вошёл только объявленный вход. Для OpenCode Go использована разбивка из квитанций провайдера. "
        "У моделей собственные токенизаторы, поэтому одинаковый текст может дать разное число токенов.", "",
    ]
    for title, stem, caption in figures:
        text.extend((f"## {title}", "", f"![{title}]({stem}.png)", "",
                     f"{caption} [PNG 2×]({stem}.png) · [Редактируемый SVG]({stem}.svg)", ""))
    text.extend(("Числа и подписи получены из проверенного CSV и итоговой сводки. "
                 "[Контрольные суммы](../quality-sha256.json) · [Лицензия шрифта Neucha](Neucha-OFL.txt)", ""))
    return "\n".join(text)
