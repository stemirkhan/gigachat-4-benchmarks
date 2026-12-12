"""Local tickets API for the frontend case, using only Python's standard library."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import re
import sqlite3
from urllib.parse import parse_qs, unquote, urlsplit


STATUSES = [
    {"id": "open", "name": "Новая"},
    {"id": "in_progress", "name": "В работе"},
    {"id": "done", "name": "Завершена"},
]
USERS = [
    {"id": 1, "name": "Алина Морозова"},
    {"id": 2, "name": "Борис Соколов"},
    {"id": 3, "name": "Виктория Лебедева"},
]
TITLES = [
    "Не загружается месячный отчёт", "Добавить сотрудника в проект", "Обновить реквизиты отдела",
    "Подключить рабочее место", "Проверить доступ к документам", "Исправить название организации",
    "Подготовить выгрузку заявок", "Восстановить доступ к кабинету", "Обновить справочник отделов",
    "Добавить новый канал продаж", "Настроить уведомления команды", "Перенести встречу с клиентом",
    "Проверить статус согласования", "Загрузить документы по договору", "Изменить ответственного менеджера",
    "Уточнить сроки поставки", "Добавить пояснение к отчёту", "Согласовать новый шаблон письма",
]
TICKET_PATH = re.compile(r"/api/tickets/([1-9][0-9]*)")


class APIError(Exception):
    def __init__(self, status, code, message):
        self.status, self.code, self.message = status, code, message


@contextmanager
def connect(path):
    connection = sqlite3.connect(path, timeout=5)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def initialize(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with connect(path) as connection:
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS tickets (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('open', 'in_progress', 'done')),
                assignee_id INTEGER REFERENCES users(id),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
        """)
        connection.executemany("INSERT OR IGNORE INTO users (id, name) VALUES (:id, :name)", USERS)
        tickets = []
        for index, title in enumerate(TITLES, 1):
            created = f"2025-11-{index:02}T09:00:00Z"
            tickets.append((index, title, f"Заявка от операционного отдела. {title}. Требуется проверить результат и сообщить команде.",
                            STATUSES[(index - 1) % len(STATUSES)]["id"],
                            None if index % 4 == 0 else (index - 1) % len(USERS) + 1, created, created))
        connection.executemany("INSERT OR IGNORE INTO tickets VALUES (?, ?, ?, ?, ?, ?, ?)", tickets)


class TicketsServer(ThreadingHTTPServer):
    def __init__(self, address, database, static_dir=None):
        self.database = Path(database).resolve()
        self.static_dir = Path(static_dir).resolve() if static_dir else None
        initialize(self.database)
        super().__init__(address, TicketsHandler)


class TicketsHandler(BaseHTTPRequestHandler):
    def json_response(self, value, status=200):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def api_error(self, error):
        self.json_response({"error": {"code": error.code, "message": error.message}}, error.status)

    def tickets(self, query):
        if set(query) - {"search", "status", "assignee_id"} or any(len(values) != 1 for values in query.values()):
            raise APIError(400, "invalid_filter", "Недопустимые параметры фильтрации")
        filters = {key: values[0] for key, values in query.items()}
        status = filters.get("status", "")
        assignee = filters.get("assignee_id", "")
        if status and status not in {item["id"] for item in STATUSES}:
            raise APIError(400, "invalid_filter", "Неизвестный статус")
        if assignee and assignee != "unassigned" and not re.fullmatch(r"[1-9][0-9]*", assignee):
            raise APIError(400, "invalid_filter", "Неверный идентификатор исполнителя")
        with connect(self.server.database) as connection:
            rows = [dict(row) for row in connection.execute("SELECT * FROM tickets ORDER BY id")]
        if status:
            rows = [row for row in rows if row["status"] == status]
        if assignee:
            value = None if assignee == "unassigned" else int(assignee)
            rows = [row for row in rows if row["assignee_id"] == value]
        search = filters.get("search", "").strip().casefold()
        return [row for row in rows if search in (row["title"] + " " + row["description"]).casefold()]

    def do_GET(self):
        address = urlsplit(self.path)
        try:
            if address.path == "/api/tickets":
                return self.json_response({"tickets": self.tickets(parse_qs(address.query, keep_blank_values=True))})
            if address.path == "/api/users":
                with connect(self.server.database) as connection:
                    users = [dict(row) for row in connection.execute("SELECT * FROM users ORDER BY id")]
                return self.json_response({"users": users})
            if address.path == "/api/statuses":
                return self.json_response({"statuses": STATUSES})
            match = TICKET_PATH.fullmatch(address.path)
            if match:
                with connect(self.server.database) as connection:
                    row = connection.execute("SELECT * FROM tickets WHERE id = ?", (int(match[1]),)).fetchone()
                if row is None:
                    raise APIError(404, "not_found", "Заявка не найдена")
                return self.json_response({"ticket": dict(row)})
            if address.path.startswith("/api/") or not self.server.static_dir:
                raise APIError(404, "not_found", "Ресурс не найден")
            return self.static_file(address.path)
        except APIError as error:
            self.api_error(error)
        except sqlite3.Error:
            self.api_error(APIError(500, "database_error", "Не удалось прочитать данные"))

    def patch_body(self):
        if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise APIError(415, "unsupported_media_type", "Ожидается JSON")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise APIError(400, "invalid_json", "Неверная длина запроса") from None
        if not 0 < length <= 65536:
            raise APIError(400, "invalid_json", "Неверный размер запроса")
        try:
            body = json.loads(self.rfile.read(length))
        except (ValueError, UnicodeError):
            raise APIError(400, "invalid_json", "Не удалось прочитать JSON") from None
        if not isinstance(body, dict) or not body or set(body) - {"status", "assignee_id"}:
            raise APIError(422, "invalid_patch", "Укажите status и/или assignee_id")
        if "status" in body and body["status"] not in [item["id"] for item in STATUSES]:
            raise APIError(422, "invalid_status", "Неизвестный статус")
        assignee = body.get("assignee_id")
        if assignee is not None and (type(assignee) is not int or assignee <= 0):
            raise APIError(422, "invalid_assignee", "Неверный идентификатор исполнителя")
        return body

    def do_PATCH(self):
        try:
            match = TICKET_PATH.fullmatch(urlsplit(self.path).path)
            if not match:
                raise APIError(404, "not_found", "Ресурс не найден")
            body = self.patch_body()
            with connect(self.server.database) as connection:
                if body.get("assignee_id") is not None:
                    user = connection.execute("SELECT id FROM users WHERE id = ?", (body["assignee_id"],)).fetchone()
                    if user is None:
                        raise APIError(422, "invalid_assignee", "Исполнитель не найден")
                changes = {**body, "updated_at": datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")}
                columns = ", ".join(f"{name} = ?" for name in changes)
                updated = connection.execute(f"UPDATE tickets SET {columns} WHERE id = ?", [*changes.values(), int(match[1])])
                if not updated.rowcount:
                    raise APIError(404, "not_found", "Заявка не найдена")
                row = connection.execute("SELECT * FROM tickets WHERE id = ?", (int(match[1]),)).fetchone()
            self.json_response({"ticket": dict(row)})
        except APIError as error:
            self.api_error(error)
        except sqlite3.Error:
            self.api_error(APIError(500, "database_error", "Не удалось сохранить заявку"))

    def static_file(self, route):
        root = self.server.static_dir
        path = (root / unquote(route).lstrip("/")).resolve()
        if not path.is_relative_to(root):
            raise APIError(404, "not_found", "Ресурс не найден")
        if path.is_dir():
            path = (path / "index.html").resolve()
        if not path.is_relative_to(root):
            raise APIError(404, "not_found", "Ресурс не найден")
        if not path.is_file():
            raise APIError(404, "not_found", "Ресурс не найден")
        content = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db", type=Path, default=Path("tickets.sqlite3"))
    parser.add_argument("--static-dir", type=Path)
    args = parser.parse_args()
    with TicketsServer((args.host, args.port), args.db, args.static_dir) as server:
        print(json.dumps({"host": server.server_address[0], "port": server.server_address[1]}), flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
