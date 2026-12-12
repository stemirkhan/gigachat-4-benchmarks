"""Install one host-owned BI case and restore the original local lab.

The two PostgreSQL databases are switched while the web and MCP processes are
stopped. Each database update is transactional. On failure both databases are
restored before those processes are started again. Callers must finish the
current agent session before installing another case.
"""

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, build_opener

if __package__:
    from .cases import CASE_IDS, SETUP_CASE_ID, TABLE_TYPES, generate
else:
    from cases import CASE_IDS, SETUP_CASE_ID, TABLE_TYPES, generate


ROOT = Path(__file__).resolve().parents[1]
STAND = ROOT / "superset"
WORK = ROOT / ".work"
BACKUPS = WORK / "suite-backup"
APP_SERVICES = ("web", "mcp")
DATABASES = ("analytics", "superset")

METADATA_SCRIPT = '''
import json
from flask import g
from superset.app import create_app

with create_app().test_request_context("/"):
    from superset import db, security_manager
    from superset.connectors.sqla.models import SqlaTable, TableColumn
    from superset.models.core import Database
    from superset.models.dashboard import Dashboard
    from superset.models.slice import Slice
    owner = security_manager.find_user(username="admin")
    if owner is None:
        raise RuntimeError("The lab owner is missing")
    g.user = owner
    finance = db.session.query(Database).filter_by(database_name="Finance").one()
    datasets = {}
    names = set(payload["tables"]) | {"monthly_payments"}
    extra_names = {"order_tags", "ingestion_runs"} - names
    for extra in db.session.query(SqlaTable).filter(
        SqlaTable.database_id == finance.id, SqlaTable.schema == "public",
        SqlaTable.table_name.in_(extra_names)
    ).all():
        db.session.delete(extra)
    for name in sorted(names):
        dataset = db.session.query(SqlaTable).filter_by(
            database_id=finance.id, schema="public", table_name=name
        ).one_or_none()
        if dataset is None:
            dataset = SqlaTable(table_name=name, schema="public", database=finance)
            db.session.add(dataset)
        dataset.description = descriptions[name]
        dataset.owners = [owner]
        dataset.sql = payload["report_sql"] if name == "monthly_payments" else None
        dataset.cache_timeout = -1
        fields = types[name]
        for column in list(dataset.columns):
            if column.column_name not in fields:
                dataset.columns.remove(column)
        existing = {column.column_name: column for column in dataset.columns}
        for field, sqltype in fields.items():
            column = existing.get(field)
            if column is None:
                column = TableColumn(column_name=field)
                dataset.columns.append(column)
            column.type = sqltype.upper()
            column.is_dttm = sqltype == "date"
            column.groupby = column.filterable = True
        db.session.flush()
        datasets[name] = dataset
    report = datasets["monthly_payments"]
    chart = db.session.query(Slice).filter_by(
        datasource_id=report.id, datasource_type="table"
    ).one()
    chart.description = "Показатель отчёта в рублях. Отчётный период — календарный месяц."
    chart.cache_timeout = -1
    context = json.loads(chart.query_context)
    context["force"] = True
    chart.query_context = json.dumps(context)
    dashboard = db.session.query(Dashboard).filter_by(slug="payments-overview").one()
    dashboard.dashboard_title = payload["title"]
    db.session.commit()
    print("SUITE_METADATA_JSON=" + json.dumps({
        "database_id": finance.id, "chart_id": chart.id, "dashboard_id": dashboard.id,
        "dataset_ids": {name: dataset.id for name, dataset in datasets.items()}
    }))
'''

DESCRIPTIONS = {
    "orders": "Заказы по каналам продаж",
    "payments": "Журнал платёжных операций в рублях. В итог входят posted, возвраты вычитаются.",
    "order_tags": "Теги заказов",
    "ingestion_runs": "Журнал загрузок платёжных данных",
    "monthly_payments": "Поступления по календарным месяцам",
}


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def sha256(path):
    with Path(path).open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def immutable_json(path, value):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    content = encoded(value)
    with tempfile.NamedTemporaryFile(dir=path.parent) as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
        try:
            os.link(stream.name, path)
        except FileExistsError:
            if path.read_bytes() != content:
                raise ValueError(f"Refusing to change an existing fixture: {path}")


def validate(case):
    if not isinstance(case, dict) or not isinstance(case.get("case_id"), str):
        raise ValueError("Case must have a string case_id")
    if case.get("title") != "Платежи по месяцам":
        raise ValueError("The active dashboard must have the neutral lab title")
    tables = case.get("tables")
    if not isinstance(tables, dict) or not {"orders", "payments"} <= tables.keys() <= TABLE_TYPES.keys():
        raise ValueError("Case has unsupported or missing tables")
    for name, rows in tables.items():
        if not isinstance(rows, list):
            raise ValueError(f"Table {name} must contain a list of records")
        for row in rows:
            if not isinstance(row, dict) or row.keys() != TABLE_TYPES[name].keys():
                raise ValueError(f"Table {name} has unexpected columns")
            if any(isinstance(value, float) and not math.isfinite(value) for value in row.values()):
                raise ValueError("Non-finite values cannot be installed")
    report = case.get("report_sql")
    if not isinstance(report, str) or not report.lstrip().upper().startswith(("SELECT ", "WITH ")):
        raise ValueError("Expected a read-only report query")
    if ";" in report.rstrip().rstrip(";"):
        raise ValueError("Only one report statement is supported")
    expected = case.get("expected", {})
    if not all(type(expected.get(key)) in (int, float) for key in ("report_october_rub", "report_november_rub")):
        raise ValueError("The fixture must contain both expected report sums")
    return case


def prepare(outdir):
    """Freeze generated cases and evaluator answers in a host-only directory."""
    outdir = Path(outdir)
    manifest = {"version": 1, "setup_case_id": SETUP_CASE_ID, "cases": []}
    for case_id in (SETUP_CASE_ID, *CASE_IDS):
        case = validate(generate(case_id))
        path = outdir / f"{case_id}.json"
        immutable_json(path, case)
        manifest["cases"].append({"case_id": case_id, "file": path.name, "sha256": sha256(path),
                                  "row_counts": {name: len(rows) for name, rows in case["tables"].items()}})
    immutable_json(outdir / "manifest.json", manifest)
    return manifest


def compose(*args, **kwargs):
    return subprocess.run(["docker", "compose", "--env-file", ".work/stand.env", *args],
                          cwd=STAND, check=True, timeout=90, **kwargs)


@contextmanager
def exclusive():
    WORK.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (WORK / "suite-fixture.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def running_apps():
    result = compose("ps", "--services", "--filter", "status=running", capture_output=True, text=True)
    return [name for name in APP_SERVICES if name in result.stdout.splitlines()]


def require_idle_sandbox():
    environment = dict(os.environ, CONTAINERS_CONF_OVERRIDE=str(ROOT / "sandbox/.work/podman.conf"))
    for network in ["gigachat-agent-net", *(f"gigachat-agent-net-{i}" for i in range(1, 7))]:
        result = subprocess.run(
            ["podman", "ps", "--filter", f"network={network}", "--filter", "name=sandbox-",
             "--format", "{{.Names}}"], env=environment, check=True, capture_output=True, text=True, timeout=15,
        )
        if result.stdout.strip():
            raise RuntimeError("Finish the active agent sandbox before changing the BI case: "
                               + ", ".join(result.stdout.splitlines()))


def stop_apps(services):
    if services:
        compose("stop", "--timeout", "15", *services, capture_output=True)


def start_apps(services):
    if services:
        # Compose start can also restart the one-shot seed dependency. Start only
        # these already-created app containers so current cases are preserved.
        identifiers = compose("ps", "--all", "--quiet", *services, capture_output=True,
                              text=True).stdout.split()
        if not identifiers:
            raise RuntimeError("The lab app containers are missing")
        subprocess.run(["docker", "start", *identifiers], check=True, capture_output=True, timeout=30)
        wait_apps(services)


def wait_apps(services):
    opener = build_opener(ProxyHandler({}))
    deadline = time.monotonic() + 45
    endpoints = {"web": ("http://127.0.0.1:18088/health", {200}),
                 "mcp": ("http://127.0.0.1:15008/mcp", {200, 400, 405, 406})}
    for service in services:
        url, accepted = endpoints[service]
        while time.monotonic() < deadline:
            try:
                with opener.open(url, timeout=1) as response:
                    code = response.status
            except HTTPError as error:
                code = error.code
            except (OSError, URLError):
                code = None
            if code in accepted:
                break
            time.sleep(0.25)
        else:
            raise TimeoutError(f"The {service} process did not become ready in 45 seconds")


def snapshot(path):
    """Save complete database dumps locally, with access restricted to the host user."""
    path = Path(path)
    if path.exists():
        verify_backup(path)
        return path
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.parent / (".snapshot-" + uuid.uuid4().hex)
    temporary.mkdir(mode=0o700)
    for database in DATABASES:
        file = temporary / f"{database}.dump"
        with file.open("xb") as target:
            os.fchmod(target.fileno(), 0o600)
            compose("exec", "-T", "db", "pg_dump", "-U", "postgres", "--format=custom",
                    "--compress=6", database, stdout=target, stderr=subprocess.PIPE)
        with file.open("rb") as source:
            compose("exec", "-T", "db", "pg_restore", "--list", stdin=source,
                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    immutable_json(temporary / "manifest.json", {"created_at_ns": time.time_ns(),
                   "sha256": {f"{database}.dump": sha256(temporary / f"{database}.dump")
                              for database in DATABASES}})
    temporary.rename(path)
    return path


def verify_backup(path):
    path = Path(path)
    manifest = json.loads((path / "manifest.json").read_text())
    for database in DATABASES:
        name = f"{database}.dump"
        if sha256(path / name) != manifest["sha256"].get(name):
            raise ValueError(f"Database backup failed SHA256 verification: {name}")


def literal(value):
    return "'" + value.replace("'", "''") + "'"


def analytics_sql(case):
    tables = case["tables"]
    statements = ["BEGIN;", "DROP TABLE IF EXISTS public.order_tags, public.ingestion_runs;",
                  "TRUNCATE public.payments, public.orders;"]
    for name in ("order_tags", "ingestion_runs"):
        if name in tables:
            fields = ", ".join(f'"{column}" {kind} NOT NULL' for column, kind in TABLE_TYPES[name].items())
            statements.append(f'CREATE TABLE public."{name}" ({fields});')
    for name in ("orders", "payments", "order_tags", "ingestion_runs"):
        if name not in tables:
            continue
        data = json.dumps(tables[name], ensure_ascii=False, allow_nan=False)
        statements.append(f'INSERT INTO public."{name}" SELECT * FROM '
                          f'json_populate_recordset(NULL::public."{name}", {literal(data)}::json);')
        statements.append(f'GRANT SELECT ON public."{name}" TO bi_reader;')
    report = case["report_sql"].rstrip().rstrip(";")
    statements.extend([f"SELECT json_object_agg(period, net_rub) FROM ({report}) AS active_report;", "COMMIT;"])
    return "\n".join(statements)


def install_analytics(case):
    result = compose("exec", "-T", "db", "psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1",
                     "-U", "postgres", "-d", "analytics", input=analytics_sql(case),
                     capture_output=True, text=True)
    sums = json.loads(result.stdout.strip())
    expected = {period: case["expected"][key] for period, key in
                (("2025-10", "report_october_rub"), ("2025-11", "report_november_rub"))}
    if sums != expected:
        raise ValueError(f"The installed report differs from its precomputed reference: {sums}")


def install_metadata(case):
    # Evaluator-only fields and opaque case IDs are never sent into the app.
    visible = {key: case[key] for key in ("title", "report_sql")}
    visible["tables"] = list(case["tables"])
    types = {**TABLE_TYPES, "monthly_payments": {"period": "text", "net_rub": "numeric"}}
    script = (f"payload = {visible!r}\ntypes = {types!r}\ndescriptions = {DESCRIPTIONS!r}\n" + METADATA_SCRIPT)
    result = compose("run", "--rm", "--no-deps", "-T", "--entrypoint", "python", "web", "-",
                     input=script, capture_output=True, text=True)
    marker = "SUITE_METADATA_JSON="
    return json.loads(next(line[len(marker):] for line in result.stdout.splitlines() if line.startswith(marker)))


def restore_databases(path):
    verify_backup(path)
    # An old snapshot may predate these tables. Remove them before pg_restore
    # drops and recreates the original orders/payments and their constraints.
    compose("exec", "-T", "db", "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-U", "postgres",
            "-d", "analytics", input="DROP TABLE IF EXISTS public.order_tags, public.ingestion_runs;",
            capture_output=True, text=True)
    for database in DATABASES:
        with (Path(path) / f"{database}.dump").open("rb") as source:
            compose("exec", "-T", "db", "pg_restore", "--clean", "--if-exists", "--single-transaction",
                    "--exit-on-error", "-U", "postgres", "-d", database, stdin=source,
                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def install(case_path):
    """Replace the active case while app listeners are stopped, returning stable-name IDs."""
    case_path = Path(case_path)
    case = validate(json.loads(case_path.read_text()))
    with exclusive():
        require_idle_sandbox()
        services = running_apps()
        changed = False
        backup = None
        try:
            stop_apps(services)
            initial = BACKUPS / "initial"
            backup = snapshot(initial if not initial.exists() else BACKUPS / f"before-install-{time.time_ns()}")
            changed = True
            install_analytics(case)
            ids = install_metadata(case)
        except BaseException:
            if changed:
                restore_databases(backup)
            start_apps(services)
            raise
        start_apps(services)
        receipt = {"case_id": case["case_id"], "case_sha256": sha256(case_path),
                   "row_counts": {name: len(rows) for name, rows in case["tables"].items()},
                   "backup_dir": str(backup), "initial_backup_dir": str(initial), **ids}
        return receipt


def restore(backup_dir):
    """Restore a verified local snapshot, retaining a recovery snapshot of current data."""
    backup_dir = Path(backup_dir)
    verify_backup(backup_dir)
    with exclusive():
        require_idle_sandbox()
        services = running_apps()
        recovery = None
        try:
            stop_apps(services)
            recovery = snapshot(BACKUPS / f"before-restore-{time.time_ns()}")
            restore_databases(backup_dir)
        except BaseException:
            if recovery is not None:
                restore_databases(recovery)
            start_apps(services)
            raise
        start_apps(services)
    return {"restored_from": str(backup_dir), "recovery_backup_dir": str(recovery),
            "restarted_services": services}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for command, parameter in (("prepare", "outdir"), ("install", "case_path"), ("restore", "backup_dir")):
        actions.add_parser(command).add_argument(parameter, type=Path)
    args = parser.parse_args()
    functions = {"prepare": (prepare, args.__dict__.get("outdir")),
                 "install": (install, args.__dict__.get("case_path")),
                 "restore": (restore, args.__dict__.get("backup_dir"))}
    function, path = functions[args.action]
    print(json.dumps(function(path), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
