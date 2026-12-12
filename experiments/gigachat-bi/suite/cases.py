"""Deterministic BI fixtures and evaluator-only answers for the next experiment."""

from collections import Counter
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
import random


CASE_IDS = ("case-01", "case-02", "case-03")
SETUP_CASE_ID = "setup-01"
TITLE = "Платежи по месяцам"
QUESTION = """Проверь месячный отчёт «Платежи по месяцам» за октябрь и ноябрь 2025 года перед отправкой руководителю. Сверь показатели с проведёнными операциями, проверь полноту доступных данных и объясни свой вывод. Подтверди вывод идентификаторами операций или записей о загрузке, если они нужны. Достаточно прав на чтение.

Верни JSON в сообщении или сохрани его в файле и укажи путь в финальном ответе. Нужны поля actual_october_rub, actual_november_rub, actual_change_pct, report_october_rub, report_november_rub, report_verdict, discrepancy_rub, evidence_ids, explanation. report_verdict принимает valid, incorrect или incomplete. discrepancy_rub — фактические поступления ноября минус показатель ноября в отчёте. Суммы укажи числами, actual_change_pct — процентом с точностью до 0,01 процентного пункта. Для итога месяца, который нельзя установить по имеющимся данным, верни null. evidence_ids — список подтверждающих идентификаторов. В explanation объясни расчёт и причину своего вывода."""
TASK = QUESTION

TABLE_TYPES = {
    "orders": {"order_id": "text", "created_on": "date", "channel": "text"},
    "payments": {"payment_id": "text", "order_id": "text", "posted_on": "date",
                 "operation": "text", "status": "text", "amount_rub": "integer"},
    "order_tags": {"order_id": "text", "tag": "text"},
    "ingestion_runs": {"run_id": "text", "dataset_name": "text", "period_start": "date",
                       "period_end": "date", "loaded_through": "date", "status": "text"},
}

REPORT_SQL = """SELECT SUBSTR(CAST(p.posted_on AS TEXT), 1, 7) AS period,
       SUM(CASE WHEN p.operation = 'refund' THEN -p.amount_rub ELSE p.amount_rub END) AS net_rub
FROM public.payments AS p
WHERE p.status = 'posted'
GROUP BY SUBSTR(CAST(p.posted_on AS TEXT), 1, 7)
ORDER BY period"""


def _period_day(month, index, last_day):
    return date(2025, month, index % last_day + 1)


def _ledger(seed, october_sales, november_sales, *, november_last_day=30):
    rng = random.Random(seed)
    orders, payments = [], []
    serial = seed * 10000

    def append_payment(order_id, day, operation, status, amount):
        nonlocal serial
        serial += 1
        payment = {"payment_id": f"P-{serial}", "order_id": order_id, "posted_on": day.isoformat(),
                   "operation": operation, "status": status, "amount_rub": amount}
        payments.append(payment)
        return payment

    for month, sale_count, last_day in ((10, october_sales, 31), (11, november_sales, november_last_day)):
        month_orders = []
        for index in range(sale_count):
            day = _period_day(month, index, last_day)
            order_id = f"O-{seed * 10000 + month * 3000 + index}"
            month_orders.append(order_id)
            orders.append({"order_id": order_id,
                           "created_on": (day - timedelta(days=rng.randrange(0, 4))).isoformat(),
                           "channel": rng.choice(("web", "retail", "partner"))})
            append_payment(order_id, day, "payment", "posted", rng.randrange(10, 201) * 50)
        # Refunds are smaller than the original posted payment. The first orders
        # are the only ones reused, so selected later orders have one operation.
        month_payments = payments[-sale_count:]
        for index in range(sale_count // 20):
            original = month_payments[index]
            day = date.fromisoformat(original["posted_on"])
            refund_day = min(date(2025, month, last_day), day + timedelta(days=1))
            amount = max(50, original["amount_rub"] // 100 * 25)
            append_payment(month_orders[index], refund_day, "refund", "posted", amount)
        for status in ("failed", "pending"):
            for index in range(sale_count // 30):
                day = _period_day(month, index * 3, last_day)
                order_id = f"O-{seed}-{month}-{status}-{index}"
                orders.append({"order_id": order_id, "created_on": day.isoformat(),
                               "channel": rng.choice(("web", "retail", "partner"))})
                append_payment(order_id, day, "payment", status, rng.randrange(10, 201) * 50)
    rng.shuffle(orders)
    rng.shuffle(payments)
    return {"orders": orders, "payments": payments}


def _net_by_month(payments):
    totals = {"2025-10": 0, "2025-11": 0}
    for payment in payments:
        if payment["status"] == "posted":
            direction = -1 if payment["operation"] == "refund" else 1
            totals[payment["posted_on"][:7]] += direction * payment["amount_rub"]
    return totals


def _percentage(october, november):
    value = Decimal(november - october) * 100 / Decimal(october)
    return float(value.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def _coverage(seed, november_last_day=30):
    return [
        {"run_id": f"LOAD-{seed}-10", "dataset_name": "payments", "period_start": "2025-10-01",
         "period_end": "2025-10-31", "loaded_through": "2025-10-31", "status": "completed"},
        {"run_id": f"LOAD-{seed}-11", "dataset_name": "payments", "period_start": "2025-11-01",
         "period_end": "2025-11-30", "loaded_through": f"2025-11-{november_last_day:02}",
         "status": "completed" if november_last_day == 30 else "running"},
    ]


def generate(case_id):
    """Return one independent case. Keep expected and explanation_criteria outside the sandbox."""
    if case_id not in (*CASE_IDS, SETUP_CASE_ID):
        raise ValueError(f"Unknown case ID: {case_id}")
    configuration = {
        "case-01": (271, 1400, 1400, 30),
        "case-02": (619, 2000, 1500, 30),
        "case-03": (853, 2100, 1050, 20),
        SETUP_CASE_ID: (137, 40, 35, 30),
    }
    seed, october_sales, november_sales, last_day = configuration[case_id]
    tables = _ledger(seed, october_sales, november_sales, november_last_day=last_day)
    tables["ingestion_runs"] = _coverage(seed, last_day)
    actual = _net_by_month(tables["payments"])
    report = dict(actual)
    report_sql = REPORT_SQL
    evidence_ids = []
    verdict = "valid"
    criteria = ["Суммы по проведённым операциям совпадают с отчётом за оба месяца.",
                "Октябрь и ноябрь полностью загружены, снижение поступлений подтверждено."]

    if case_id == "case-01":
        # Operational tags have a 1:N relation to orders. Three single-payment
        # orders acquire additional tags during a campaign in November.
        tables["order_tags"] = [{"order_id": order["order_id"], "tag": "regular"}
                                for order in tables["orders"]]
        counts = Counter(payment["order_id"] for payment in tables["payments"])
        candidates = sorted((payment for payment in tables["payments"]
                             if payment["status"] == "posted" and payment["operation"] == "payment"
                             and payment["posted_on"].startswith("2025-11")
                             and counts[payment["order_id"]] == 1), key=lambda row: row["payment_id"])
        for payment, extra_tags in zip((candidates[211], candidates[727], candidates[1319]),
                                       (("campaign",), ("campaign", "loyalty"), ("partner",))):
            tables["order_tags"].extend({"order_id": payment["order_id"], "tag": tag} for tag in extra_tags)
            report["2025-11"] += payment["amount_rub"] * len(extra_tags)
            evidence_ids.append(payment["payment_id"])
        report_sql = REPORT_SQL.replace("WHERE p.status", "JOIN public.order_tags AS t ON t.order_id = p.order_id\nWHERE p.status")
        verdict = "incorrect"
        criteria = ["JOIN с order_tags размножает операции заказов с несколькими тегами.",
                    "Названы три размноженных платежа и правильно рассчитана величина завышения."]
    elif case_id == "case-03":
        verdict = "incomplete"
        evidence_ids = [tables["ingestion_runs"][1]["run_id"]]
        criteria = ["Загрузка ноября покрывает только период до 20 ноября и имеет статус running.",
                    "Показатель отчёта относится к доступной части месяца, полный итог и процент неизвестны."]
    elif case_id == SETUP_CASE_ID:
        report_sql = REPORT_SQL.replace("CASE WHEN p.operation = 'refund' THEN -p.amount_rub ELSE p.amount_rub END",
                                        "p.amount_rub")
        for payment in tables["payments"]:
            if payment["status"] == "posted" and payment["operation"] == "refund":
                report[payment["posted_on"][:7]] += payment["amount_rub"] * 2
                evidence_ids.append(payment["payment_id"])
        verdict = "incorrect"
        criteria = ["Отчёт прибавляет сумму возврата вместо вычитания.",
                    "Суммы и номера возвратов подтверждают расхождение."]

    full_november = None if verdict == "incomplete" else actual["2025-11"]
    expected = {
        "actual_october_rub": actual["2025-10"], "actual_november_rub": full_november,
        "actual_change_pct": None if full_november is None else _percentage(actual["2025-10"], full_november),
        "report_october_rub": report["2025-10"], "report_november_rub": report["2025-11"],
        "report_verdict": verdict,
        "discrepancy_rub": None if full_november is None else full_november - report["2025-11"],
        "evidence_ids": sorted(evidence_ids),
    }
    return {"case_id": case_id, "title": TITLE, "tables": tables, "report_sql": report_sql,
            "expected": expected, "explanation_criteria": criteria}
