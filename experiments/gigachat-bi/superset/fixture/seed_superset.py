"""Register the two source datasets, a virtual reporting dataset and its dashboard."""

import json
import os

from flask import g
from sqlalchemy.engine.url import make_url

from superset.app import create_app


REPORT_SQL = """
SELECT to_char(p.posted_on, 'YYYY-MM') AS period,
       SUM(CASE WHEN p.operation = 'refund' THEN -p.amount_rub
                ELSE p.amount_rub END) AS net_rub
FROM public.payments AS p
JOIN public.orders AS o ON o.order_id = p.order_id
WHERE p.status = 'posted'
  AND date_trunc('month', o.created_on) = date_trunc('month', p.posted_on)
GROUP BY to_char(p.posted_on, 'YYYY-MM')
""".strip()

DATASETS = {
    "orders": ("Заказы по каналам продаж", [
        ("order_id", "TEXT", "Номер заказа"),
        ("created_on", "DATE", "Дата оформления"),
        ("channel", "TEXT", "Канал"),
    ]),
    "payments": ("Журнал платёжных операций в рублях", [
        ("payment_id", "TEXT", "Номер операции"),
        ("order_id", "TEXT", "Номер заказа"),
        ("posted_on", "DATE", "Дата операции"),
        ("operation", "TEXT", "Тип операции"),
        ("status", "TEXT", "Статус проведения"),
        ("amount_rub", "NUMERIC(12,2)", "Сумма, ₽"),
    ]),
    "monthly_payments": ("Чистые поступления по месяцам", [
        ("period", "TEXT", "Месяц"),
        ("net_rub", "NUMERIC", "Оплаты за вычетом возвратов, ₽"),
    ]),
}


def dashboard_layout(chart):
    root, grid, row, header = "ROOT_ID", "GRID_ID", "ROW-payments", "HEADER_ID"
    key = f"CHART-{chart.id}"
    return {
        "DASHBOARD_VERSION_KEY": "v2",
        root: {"id": root, "type": "ROOT", "children": [grid]},
        grid: {"id": grid, "type": "GRID", "children": [row], "parents": [root]},
        header: {"id": header, "type": "HEADER", "meta": {"text": "Платежи по месяцам"}},
        row: {"id": row, "type": "ROW", "children": [key], "parents": [root, grid],
              "meta": {"background": "BACKGROUND_TRANSPARENT"}},
        key: {"id": key, "type": "CHART", "parents": [root, grid, row], "children": [],
              "meta": {"chartId": chart.id, "sliceName": chart.slice_name,
                       "uuid": str(chart.uuid), "width": 12, "height": 32}},
    }


def seed():
    from superset import db, security_manager
    from superset.connectors.sqla.models import SqlaTable, TableColumn
    from superset.models.core import Database
    from superset.models.dashboard import Dashboard
    from superset.models.slice import Slice

    session = db.session
    owner = security_manager.find_user(username=os.environ.get("BI_OWNER", "admin"))
    if owner is None:
        raise RuntimeError("Create the Superset owner before running the fixture.")
    g.user = owner
    uri = os.environ["BI_DATABASE_URI"]
    address = make_url(uri)
    if address.get_backend_name() != "postgresql" or address.database != "analytics":
        raise ValueError("The fixture requires the PostgreSQL analytics database.")

    database = session.query(Database).filter_by(database_name="Finance").one_or_none()
    if database is None:
        database = Database(database_name="Finance")
        session.add(database)
    database.set_sqlalchemy_uri(uri)
    database.expose_in_sqllab = True
    database.allow_dml = database.allow_ctas = database.allow_cvas = False
    session.flush()

    datasets = {}
    for name, (description, fields) in DATASETS.items():
        dataset = session.query(SqlaTable).filter_by(
            database_id=database.id, schema="public", table_name=name
        ).one_or_none()
        if dataset is None:
            dataset = SqlaTable(table_name=name, schema="public", database=database)
            session.add(dataset)
        dataset.description = description
        dataset.owners = [owner]
        dataset.sql = REPORT_SQL if name == "monthly_payments" else None
        existing = {c.column_name: c for c in dataset.columns}
        for key, sqltype, label in fields:
            column = existing.get(key)
            if column is None:
                column = TableColumn(column_name=key)
                dataset.columns.append(column)
            column.type, column.verbose_name = sqltype, label
            column.is_dttm = sqltype == "DATE"
            column.groupby = column.filterable = True
        session.flush()
        datasets[name] = dataset

    report = datasets["monthly_payments"]
    title = "Оплаты за вычетом возвратов"
    chart = session.query(Slice).filter_by(
        slice_name=title, datasource_id=report.id, datasource_type="table"
    ).one_or_none()
    if chart is None:
        chart = Slice(slice_name=title, datasource_id=report.id, datasource_type="table")
        session.add(chart)
    chart.viz_type = "table"
    chart.description = "Показатель отчёта в рублях. Отчётный период — календарный месяц."
    chart.owners = [owner]
    session.flush()
    form = {
        "datasource": f"{report.id}__table", "slice_id": chart.id, "viz_type": "table",
        "query_mode": "raw", "all_columns": ["period", "net_rub"], "row_limit": 100,
        "order_by_cols": [json.dumps(["period", True])],
        "table_timestamp_format": "smart_date", "adhoc_filters": [],
    }
    chart.params = json.dumps(form)
    chart.query_context = json.dumps({
        "datasource": {"id": report.id, "type": "table"},
        "force": False, "form_data": form, "result_format": "json", "result_type": "full",
        "queries": [{"columns": form["all_columns"], "orderby": [["period", True]],
                     "row_limit": 100, "filters": [], "metrics": [], "extras": {},
                     "time_range": "No filter", "is_timeseries": False}],
    })
    dashboard = session.query(Dashboard).filter_by(slug="payments-overview").one_or_none()
    if dashboard is None:
        dashboard = Dashboard(slug="payments-overview")
        session.add(dashboard)
    dashboard.dashboard_title = "Платежи по месяцам"
    dashboard.published = True
    dashboard.owners = [owner]
    dashboard.slices = [chart]
    dashboard.json_metadata = "{}"
    dashboard.position_json = json.dumps(dashboard_layout(chart), ensure_ascii=False)
    session.commit()
    print(json.dumps({"dashboard_id": dashboard.id, "slug": dashboard.slug,
                      "chart_id": chart.id, "database_id": database.id,
                      "dataset_ids": {name: item.id for name, item in datasets.items()}}))


if __name__ == "__main__":
    app = create_app()
    with app.test_request_context("/"):
        seed()
