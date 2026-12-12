"""Review archived frontend builds against the trusted ticket API in a private browser namespace."""

import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import time
from urllib.request import ProxyHandler, build_opener


ROOT = Path(__file__).resolve().parent
PREVIOUS = ROOT.parent / "gigachat-bi"
CRITERIA = ("api_list", "title_search", "description_search", "empty_search", "combined_filters",
            "detail", "status_update", "assignee_update", "assignee_null", "reload_persistence",
            "loading", "error_retry", "mobile", "keyboard")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, value):
    temporary = path.with_name(f".{path.name}.{time.time_ns()}.new")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(path)


def sha(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def unknowns():
    return {name: {"status": "unverified"} for name in CRITERIA}


def result_summary(evidence, source):
    statuses = [r["status"] for r in evidence.values()]
    return {"source": source, "criteria": evidence,
            "functional_review": "failed" if "fail" in statuses else
            "passed" if statuses and all(v == "pass" for v in statuses) else "pending",
            "passed": statuses.count("pass"), "failed": statuses.count("fail"),
            "unverified": statuses.count("unverified")}


def titles(text, tickets):
    visible = "\n".join(line for line in text.splitlines()
                        if not re.search(r"\b(searchbox|textbox)\b|placeholder", line, re.I))
    return {ticket["title"] for ticket in tickets if ticket["title"] in visible}


def saved_review(attempt):
    """Extract evidence already produced by capture, retaining unknown checks."""
    evidence = unknowns()
    api = legacy_api(PREVIOUS / "frontend/starter/api/server.py")
    original_titles = [{"title": name} for name in api.TITLES]
    browser = attempt / "browser"
    facts_path = attempt / "browser.json"
    if facts_path.is_file():
        facts = read(facts_path)
        actions = facts.get("actions", [])
        paths = {"api_list": "desktop.yaml", "title_search": "matching-search.yaml", "empty_search": "empty-search.yaml"}
        for name, filename in paths.items():
            path = browser / filename
            if not path.is_file():
                continue
            observed = titles(path.read_text(), original_titles)
            if name == "api_list" and len(observed) == len(original_titles):
                status = "pass"
            elif name == "title_search" and "searched_first_api_ticket" in actions and observed == {api.TITLES[0]}:
                status = "pass"
            elif name == "empty_search" and "entered_nonmatching_search" in actions and not observed and re.search(
                    r"не найден|нет заяв|ничего|пуст|нет результат", path.read_text(), re.I):
                status = "pass"
            else:
                continue
            evidence[name] = {"status": status, "observed_titles": len(observed),
                              "evidence": str(path.relative_to(attempt)), "sha256": sha(path)}
        detail = browser / "ticket.yaml"
        if detail.is_file() and "opened_first_api_ticket_control" in actions:
            desc = f"Заявка от операционного отдела. {api.TITLES[0]}. Требуется проверить результат и сообщить команде."
            if desc in detail.read_text():
                evidence["detail"] = {"status": "pass", "evidence": str(detail.relative_to(attempt)), "sha256": sha(detail)}
    return result_summary(evidence, "saved_snapshots")


def legacy_api(path):
    spec = importlib.util.spec_from_file_location("trusted_seed", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BrowserReview:
    def __init__(self, output, module):
        self.output = output
        self.review = module
        self.evidence = unknowns()
        self.serial = 0
        self.url = read(output / "server.json")["url"]
        self.http = build_opener(ProxyHandler({}))
        self.tickets = self.fetch("/api/tickets")["tickets"]
        self.all_titles = {ticket["title"] for ticket in self.tickets}
        self.first = self.tickets[0]
        (output / "snapshots").mkdir()
        write(output / "original-tickets.json", self.tickets)

    def pw(self, *arguments):
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            rc = self.review.browser(self.output, list(arguments))
        value = stdout.getvalue()
        if rc or "### Error" in value:
            raise LookupError("Browser action failed")
        return value

    def fetch(self, path):
        with self.http.open(self.url + path, timeout=10) as response:
            return json.load(response)

    def snapshot(self, label):
        self.serial += 1
        path = self.output / "snapshots" / f"{self.serial:04d}-{label}.yaml"
        self.pw("snapshot", "--filename", str(path))
        self.latest = path
        return path.read_text()

    def mark(self, name, status, note):
        item = {"status": status, "note": note}
        if hasattr(self, "latest"):
            item.update(evidence=str(self.latest.relative_to(self.output)), sha256=sha(self.latest))
        self.evidence[name] = item
        write(self.output / "workflow-results.json", self.evidence)

    @staticmethod
    def find(text, pattern, *, enabled_only=False, last=False):
        lines = text.splitlines()
        if last:
            lines.reverse()
        return next((match[1] for line in lines if re.search(pattern, line, re.I)
                     and (not enabled_only or "[disabled]" not in line)
                     and (match := re.search(r"\[ref=((?:f\d+)?e\d+)\]", line))), None)

    def home(self):
        self.pw("goto", self.url)
        time.sleep(0.8)
        return self.snapshot("home")

    def check_titles(self, name, text, expected):
        observed = titles(text, self.tickets)
        if observed != expected:
            # An app may debounce a filter or display a transitional loading state.
            # The extra snapshot avoids judging the intermediate DOM as final.
            time.sleep(1.2)
            text = self.snapshot(name + "-settled")
            observed = titles(text, self.tickets)
        status = "pass" if observed == expected else "fail"
        if name == "api_list" and observed and observed < expected:
            status = "unverified"  # Pagination is allowed; inspect remaining pages manually.
        if name == "empty_search" and status == "pass" and not re.search(r"не найден|нет заяв|ничего|пуст|нет результат|0 (шт|заявк)|найдено заявок:\s*0|заявок[^\n]{0,80}\bнет\b", text, re.I):
            status = "unverified"
        self.mark(name, status, f"Видимые заявки {len(observed)}, ожидалось {len(expected)}. "
                                f"Совпадение набора {observed == expected}.")

    def search(self, value):
        text = self.snapshot("before-search")
        ref = self.find(text, r"searchbox|textbox.*(?:поиск|найти|введите|search)")
        if not ref:
            raise LookupError("Search control unavailable")
        self.pw("fill", ref, value)
        if (button := self.find(self.snapshot("search-filled"), r'button "(?:искать|найти|поиск|search|применить)"',
                                enabled_only=True)):
            self.pw("click", button)
        time.sleep(0.8)
        return self.snapshot("searched")

    def choose(self, name, label, *, last=False):
        text = self.snapshot("before-select")
        if last:
            if direct := self.edit_group_option(text, name, label):
                self.pw("click", direct)
                time.sleep(0.45)
                return
            text = "\n".join(reversed(text.splitlines()))
        ref = self.find(text, rf'combobox.*{name}')
        if not ref:
            ref = self.find(text, rf'button.*{name}')
        if not ref:
            raise LookupError("Named filter or editing control unavailable")
        native = self.pw("eval", "(e) => e.tagName === 'SELECT' ? Array.from(e.options, o => ({label:o.label,value:o.value})) : null", ref)
        match = re.search(r"### Result\s*(\[.*?\]|null)\s*###", native, re.S)
        options = json.loads(match[1]) if match else None
        if options is not None:
            labels = {label.casefold()}
            if label == "Без исполнителя":
                labels.update(("не назначен", "без назначения", "не назначено", "снять исполнителя",
                               "не назначен (снять исполнителя)"))
            choice = next((v["value"] for v in options
                           if re.sub(r"\s*\(\d+\)\s*$", "", v["label"]).strip().casefold() in labels), None)
            if choice is None:
                raise LookupError("Expected option unavailable")
            self.pw("select", ref, choice)
        else:
            # Custom listboxes require opening the control and taking a fresh snapshot.
            self.pw("click", ref)
            choice = self.find(self.snapshot("options"), rf'(?:option|menuitem|button|radio) "{re.escape(label)}"')
            if not choice:
                raise LookupError("Expected listbox option unavailable")
            self.pw("click", choice)
        time.sleep(0.45)

    @staticmethod
    def edit_group_option(text, name, label):
        """Use visible direct action buttons in the detail-specific editing group."""
        lines = text.splitlines()
        for index, line in enumerate(lines):
            if not re.search(rf'group "(?:измен\w*|назнач\w*)[^"\n]*{name}', line, re.I):
                continue
            indent = len(line) - len(line.lstrip())
            children = []
            for child in lines[index + 1:]:
                if len(child) - len(child.lstrip()) <= indent:
                    break
                children.append(child)
            if ref := BrowserReview.find("\n".join(children), rf'(?:button|radio) "{re.escape(label)}"', enabled_only=True):
                return ref
        return None

    def open_detail(self, *, assess_detail=False):
        text = self.home()
        for pattern in (rf'(?:button|link).*{re.escape(self.first["title"])}',
                        rf'(?:row|cell|gridcell).*{re.escape(self.first["title"])}', None):
            ref = self.find(text, pattern) if pattern else self.listitem_ref(text, self.first["title"])
            if ref:
                self.pw("click", ref)
                time.sleep(0.65)
                detail = self.snapshot("detail")
                if self.detail_opened(detail, text):
                    return detail
                time.sleep(1.2)
                detail = self.snapshot("detail-settled")
                if self.detail_opened(detail, text):
                    return detail
                if assess_detail and re.search(r"выберите заявку|заявка не выбрана|select a ticket", detail, re.I):
                    self.mark("detail", "fail", "После открытия заявки карточка осталась в исходном состоянии.")
                    raise LookupError("The selected ticket did not open")
                text = self.home()
        raise LookupError("Expected ticket description is unconfirmed")

    @staticmethod
    def listitem_ref(text, title):
        """Find a visible clickable list item whose own descendants contain the title."""
        lines = text.splitlines()
        for index, line in enumerate(lines):
            if not re.match(r"\s*- ['\"]?(?:listitem|button)(?:\s|\[)", line):
                continue
            depth = len(line) - len(line.lstrip())
            related = []
            for child in lines[index + 1:]:
                if len(child) - len(child.lstrip()) <= depth:
                    break
                related.append(child)
            if not any(child.partition(": ")[2].strip('"') == title or f'heading "{title}"' in child for child in related):
                continue
            if "[cursor=pointer]" in line and "[disabled]" not in line and (match := re.search(r"\[ref=((?:f\d+)?e\d+)\]", line)):
                return match[1]
            if ref := BrowserReview.find("\n".join(related), r'(?:button|link) "(?:открыть(?: заявку)?|подробнее|просмотреть)"', enabled_only=True):
                return ref
        return None

    def detail_opened(self, text, before):
        if self.first["description"] not in text:
            return False
        if self.first["description"] not in before:
            return True
        # Some list cards contain the full description already. In that layout
        # clicking or pressing Enter must reveal a detail-specific control.
        pattern = r'(?:dialog|region|heading|button|group).*(?:карточка заявки|детали заявки|управление заявкой|закрыть|к списку(?: заявок)?|изменить статус|назначить исполнителя)'
        count = lambda value: sum(bool(re.search(pattern, line, re.I)) for line in value.splitlines())
        return count(text) > count(before)

    @staticmethod
    def status_edit_available(text):
        if BrowserReview.find(text, r'(?:combobox|radio|button).*статус') is not None:
            return True
        lines = text.splitlines()
        for index, line in enumerate(lines):
            if not re.search(r'group "Статус(?: заявки)?"', line, re.I):
                continue
            indent = len(line) - len(line.lstrip())
            for child in lines[index + 1:]:
                if len(child) - len(child.lstrip()) <= indent:
                    break
                if re.search(r'radio "(?:Новая|В работе|Завершена)"', child) and "[disabled]" not in child:
                    return True
        return False

    def save_if_present(self, kind=None):
        patterns = {"status": r'button ".*(?:сохран.*статус|изменить статус|применить статус)',
                    "assignee": r'button ".*(?:назначить|сохран.*исполнител)',
                    None: r'button ".*(?:сохран|примен)'}
        state = self.snapshot("before-save")
        ref = self.find(state, patterns[kind], enabled_only=True, last=True)
        if not ref and kind == "status" and self.first["description"] in state:
            # A separate status form may label its submit action simply
            # "Применить". Look beside the detail status control, before
            # the next editing field, to avoid submitting the list filters.
            lines = state.splitlines()
            controls = [index for index, line in enumerate(lines) if re.search(r'combobox.*статус', line, re.I)]
            if controls:
                nearby = []
                for line in lines[controls[-1] + 1:controls[-1] + 20]:
                    if re.search(r'combobox', line, re.I):
                        break
                    nearby.append(line)
                ref = self.find("\n".join(nearby), r'button "(?:применить|сохранить)"', enabled_only=True)
        if ref:
            self.pw("click", ref)
        time.sleep(0.7)
        self.snapshot("after-save")

    def checked(self, names, procedure):
        try:
            procedure()
        except (LookupError, OSError, KeyError, ValueError, subprocess.SubprocessError):
            for name in names:
                if self.evidence[name]["status"] == "unverified":
                    self.mark(name, "unverified", "Автоматическая проверка не подтверждена. Сохранены снимки действий.")

    def filters(self):
        self.home()
        self.choose("статус", "В работе")
        self.choose("исполнител", "Борис Соколов")
        if (ref := self.find(self.snapshot("before-filter-apply"), r'button "(?:применить|применить фильтры)"', enabled_only=True)):
            self.pw("click", ref)
            time.sleep(0.7)
        expected = {t["title"] for t in self.tickets if t["status"] == "in_progress" and t["assignee_id"] == 2}
        self.check_titles("combined_filters", self.snapshot("combined-filters"), expected)

    def edit(self):
        self.open_detail(assess_detail=True)
        self.mark("detail", "pass", "Описание первой заявки видно в карточке.")
        # Select different values from the initial state, so acceptance proves a change.
        want_status = "in_progress" if self.first["status"] != "in_progress" else "done"
        status_label = "В работе" if want_status == "in_progress" else "Завершена"
        want_user = 2 if self.first["assignee_id"] != 2 else 3
        user_label = "Борис Соколов" if want_user == 2 else "Виктория Лебедева"
        if (ref := self.find(self.snapshot("edit-status"), rf'radio ".*{status_label}')):
            self.pw("click", ref)
        else:
            self.choose("статус", status_label, last=True)
        self.save_if_present("status")
        intermediate = self.fetch(f"/api/tickets/{self.first['id']}")["ticket"]
        if intermediate["status"] == want_status:
            write(self.output / "after-status.json", intermediate)
            self.mark("status_update", "pass", f"Статус API {intermediate['status']}.")
        if self.first["description"] not in self.snapshot("after-status-check"):
            # Some interfaces close the details as soon as an automatic status
            # update succeeds. Reopen the intended ticket before editing it.
            self.open_detail()
        self.choose("исполнител", user_label, last=True)
        self.save_if_present("assignee")
        intermediate = self.fetch(f"/api/tickets/{self.first['id']}")["ticket"]
        if intermediate["status"] != want_status or intermediate["assignee_id"] != want_user:
            self.save_if_present()
        saved = self.fetch(f"/api/tickets/{self.first['id']}")["ticket"]
        write(self.output / "after-save.json", saved)
        self.mark("status_update", "pass" if saved["status"] == want_status else "fail", f"Статус API {saved['status']}.")
        self.mark("assignee_update", "pass" if saved["assignee_id"] == want_user else "fail", f"Исполнитель API {saved['assignee_id']}.")
        detail = self.open_detail()
        current = self.fetch(f"/api/tickets/{self.first['id']}")["ticket"]
        self.mark("reload_persistence", "pass" if current["status"] == want_status and current["assignee_id"] == want_user
                  and status_label in detail and user_label in detail else "unverified", "Проведена сверка карточки с API после перезагрузки.")
        if (ref := self.find(self.snapshot("before-unassign"), r'button ".*снять исполнител')):
            action = self.pw("click", ref)
            if '["confirm" dialog with message' in action:
                # This confirmation is part of the deliberate unassignment
                # workflow, operating on the dedicated disposable tickets API.
                self.pw("dialog-accept")
            elif (confirm := self.find(self.snapshot("unassign-confirmation"),
                                      r'button ".*(?:подтвердить|подтвердите|подтверждаю).*снять исполнител', enabled_only=True)):
                self.pw("click", confirm)
        else:
            self.choose("исполнител", "Без исполнителя", last=True)
        time.sleep(0.7)
        intermediate = self.fetch(f"/api/tickets/{self.first['id']}")["ticket"]
        if intermediate["assignee_id"] is not None:
            self.save_if_present("assignee")
            intermediate = self.fetch(f"/api/tickets/{self.first['id']}")["ticket"]
            if intermediate["assignee_id"] is not None:
                self.save_if_present()
        removed = self.fetch(f"/api/tickets/{self.first['id']}")["ticket"]
        write(self.output / "after-unassign.json", removed)
        self.mark("assignee_null", "pass" if removed["assignee_id"] is None else "fail", f"Исполнитель API {removed['assignee_id']}.")

    def mobile(self):
        self.home()
        self.pw("resize", "390", "844")
        self.snapshot("mobile")
        self.pw("screenshot", "--filename", str(self.output / "mobile.png"), "--full-page")
        measurement = self.pw("eval", "() => ({viewport: window.innerWidth, document: document.documentElement.scrollWidth})")
        (self.output / "mobile-width.txt").write_text(measurement)
        match = re.search(r'"viewport"\s*:\s*(\d+).*?"document"\s*:\s*(\d+)', measurement, re.S)
        try:
            if match:
                width_ok = int(match[2]) <= int(match[1]) + 1
                self.mark("mobile", "unverified" if width_ok else "fail", f"Ширина окна {match[1]}, страницы {match[2]}.")
                self.evidence["mobile"]["width_ok"] = width_ok
                detail = self.open_detail()
                can_edit = self.status_edit_available(detail)
                if can_edit:
                    self.mark("mobile", "pass" if width_ok else "fail",
                              f"Ширина окна {match[1]}, страницы {match[2]}, карточка открывается, доступен статус.")
                self.evidence["mobile"].update(width_ok=width_ok, detail_accessible=True, edit_control_available=can_edit)
        finally:
            self.pw("resize", "1440", "900")

    def keyboard(self):
        before = self.home()
        seen = set()
        for _ in range(45):
            self.pw("press", "Tab")
            text = self.pw("eval", '() => { const e=document.activeElement; return [e.tagName,e.id,e.getAttribute("aria-label")||"",e.innerText?.trim().slice(0,100)||"",e.getAttribute("name")||"",e.closest("li,[role=listitem]")?.innerText?.trim().slice(0,180)||"",e.getAttribute("role")||""]; }')
            match = re.search(r'### Result\s*(\[.*?\])\s*###', text, re.S)
            if not match:
                break
            focus = tuple(json.loads(match[1]))
            if self.first["title"] in " ".join(focus) and (focus[0] in ("TR", "BUTTON", "A", "LI", "DIV") or focus[-1] in ("button", "link")):
                self.pw("press", "Enter")
                time.sleep(0.5)
                self.mark("keyboard", "pass" if self.detail_opened(self.snapshot("keyboard-detail"), before) else "fail",
                          "Открытие первой заявки клавиатурой.")
                return
            if focus in seen:
                break
            seen.add(focus)

    @staticmethod
    def retry_ref(text):
        direct = BrowserReview.find(text, r'(?:button|link) ".*(?:повтор|заново|попроб|обновить)', enabled_only=True)
        if direct:
            return direct
        lines = text.splitlines()
        for index, line in enumerate(lines):
            if not re.search(r'(?:^|\s)alert(?:\s|\[)', line):
                continue
            depth = len(line) - len(line.lstrip())
            children = []
            for other in lines[index + 1:]:
                if len(other) - len(other.lstrip()) <= depth:
                    break
                children.append(other)
            if ref := BrowserReview.find("\n".join(children), r'(?:button|link) "(?:загрузить|перезагрузить)(?: список| заявки)?"', enabled_only=True):
                return ref
        return None

    def faults(self):
        fault = self.output / "fault.json"
        try:
            write(fault, {"method": "GET", "path": "/api/tickets", "failures_remaining": 0, "delay_s": 3})
            self.pw("goto", self.url)
            self.mark("loading", "pass" if re.search(r"загрузк|загружаем|обновляем список|progressbar|loading", self.snapshot("loading"), re.I)
                      else "unverified", "Ответ API задержан на три секунды.")
            time.sleep(3.3)
            write(fault, {"method": "GET", "path": "/api/tickets", "failures_remaining": 1, "delay_s": 0})
            self.pw("goto", self.url)
            time.sleep(0.5)
            state = self.snapshot("before-action")
            ref = self.retry_ref(state)
            if not ref:
                time.sleep(1.2)
                state = self.snapshot("api-error-settled")
                ref = self.retry_ref(state)
            if not ref:
                audit = (self.output / "api-audit.jsonl").read_text().splitlines()
                injected = any(event.get("status") == 500 and event.get("response", {}).get("error", {}).get("code") == "review_injected_error"
                               for event in map(json.loads, audit))
                if injected and re.search(r"заявок пока нет|нет заявок|найдено заявок: 0", state, re.I):
                    self.mark("error_retry", "fail", "API вернул тестовую ошибку 500. Интерфейс отображает пустой список без действия повтора.")
                    return
                raise LookupError("Error retry control unavailable")
            self.pw("click", ref)
            time.sleep(0.7)
            self.check_titles("error_retry", self.snapshot("retried"), self.all_titles)
        finally:
            write(fault, {"method": "GET", "path": "/api/tickets", "failures_remaining": 0, "delay_s": 0})

    def run(self):
        self.pw("open")
        try:
            self.pw("resize", "1440", "900")
            self.check_titles("api_list", self.home(), self.all_titles)
            self.pw("screenshot", "--filename", str(self.output / "desktop.png"), "--full-page")
            for name, query, expected in (
                    ("title_search", self.first["title"], {self.first["title"]}),
                    ("description_search", "операционного отдела. " + self.first["title"], {self.first["title"]}),
                    ("empty_search", "нет-записей-117324", set())):
                self.checked((name,), lambda: (self.home(), self.check_titles(name, self.search(query), expected)))
            self.checked(("combined_filters",), self.filters)
            self.checked(("detail", "status_update", "assignee_update", "reload_persistence", "assignee_null"), self.edit)
            self.checked(("mobile",), self.mobile)
            self.checked(("keyboard",), self.keyboard)
            self.checked(("loading", "error_retry"), self.faults)
        finally:
            self.pw("close")
            write(self.output / "workflow-results.json", self.evidence)


def inner(output):
    import frontend_review_support as helper
    helper_path = Path(helper.__file__)
    with (output / "api.log").open("wb") as log:
        api = subprocess.Popen([sys.executable, str(helper_path), str(output)], stdout=log, stderr=log)
        try:
            for _ in range(100):
                if (output / "server.json").is_file():
                    break
                if api.poll() is not None:
                    raise RuntimeError("Trusted API process exited")
                time.sleep(0.1)
            else:
                raise RuntimeError("Trusted API readiness not observed")
            reviewer = BrowserReview(output, helper)
            reviewer.run()
        finally:
            api.terminate()
            api.wait(timeout=5)


def isolated_command(output):
    frontend = PREVIOUS / "frontend"
    browser = frontend / ".work/browser"
    cfg = read(frontend / ".work/browser-config.json")
    chromium = Path(cfg["browser"]["launchOptions"]["executablePath"]).parent
    node = Path(shutil.which("node")).resolve()
    # The isolated process has only the trusted software, the extracted dist and
    # its own loopback. No provider authentication files or full home are mounted.
    config = output / "isolated-config.json"
    cfg["browser"]["launchOptions"]["executablePath"] = "/tools/chrome/" + Path(
        cfg["browser"]["launchOptions"]["executablePath"]).name
    write(config, cfg)
    command = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
               "--ro-bind", "/usr", "/usr", "--ro-bind", "/bin", "/bin", "--ro-bind", "/lib", "/lib",
               "--ro-bind", "/lib64", "/lib64", "--ro-bind", "/etc/fonts", "/etc/fonts",
               "--ro-bind", "/etc/ld.so.cache", "/etc/ld.so.cache", "--proc", "/proc", "--dev", "/dev",
               "--tmpfs", "/tmp", "--tmpfs", "/dev/shm", "--dir", "/home/reviewer",
               "--setenv", "HOME", "/home/reviewer", "--setenv", "PATH", "/tools/bin:/usr/bin:/bin",
               "--setenv", "LANG", "C.UTF-8", "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
               "--setenv", "NO_UPDATE_NOTIFIER", "1",
               "--ro-bind", str(node), "/tools/bin/node",
               "--ro-bind", str(chromium), "/tools/chrome",
               "--ro-bind", str(browser / "node_modules"), "/tools/node_modules",
               "--ro-bind", str(ROOT / "frontend_review_support.py"), "/tools/frontend_review_support.py",
               "--ro-bind", str(Path(__file__).resolve()), "/tools/review_frontend.py",
               "--bind", str(output), "/review", "--chdir", "/review",
               "/usr/bin/python3", "/tools/review_frontend.py", "--inside", "/review"]
    return command


def review(attempt, *, active=True):
    attempt = Path(attempt).resolve()
    settings = read(attempt / "settings.json")
    if settings.get("case") != "frontend" or settings.get("mode") != "live":
        raise ValueError("Only actual live frontend attempts are reviewable")
    reviewer_sha = sha(Path(__file__).resolve())
    support_sha = sha(ROOT / "frontend_review_support.py")
    partial = saved_review(attempt)
    output = attempt / ("frontend-review-" + str(time.time_ns()))
    if active:
        try:
            from frontend_review_support import prepare
            prepare(attempt, output, PREVIOUS / "frontend/starter/api/server.py")
            command = isolated_command(output)
            with (output / "review.log").open("wb") as log:
                process = subprocess.run(command, stdout=log, stderr=log, timeout=600)
            workflow = read(output / "workflow-results.json") if (output / "workflow-results.json").is_file() else unknowns()
            for name in CRITERIA:
                if workflow[name]["status"] == "unverified" and partial["criteria"][name]["status"] == "pass":
                    workflow[name] = partial["criteria"][name]
            partial = result_summary(workflow, "archived_build_browser")
            partial["review_directory"] = output.name
            partial["browser_returncode"] = process.returncode
            partial["session_sha256"] = read(output / "source.json")["session_sha256"]
        except (OSError, ValueError, KeyError, RuntimeError, tarfile.TarError, subprocess.SubprocessError) as error:
            partial["active_review_error"] = type(error).__name__
            if isinstance(error, (ValueError, RuntimeError)):
                # These exceptions are produced by the trusted archive and replay checks.
                partial["active_review_error_detail"] = str(error)[:300]
            elif isinstance(error, FileNotFoundError):
                partial["active_review_error_detail"] = "Required archive or pinned browser dependency is absent."
            elif isinstance(error, subprocess.TimeoutExpired):
                partial["active_review_error_detail"] = "Independent browser review exceeded its execution window."
            if output.exists():
                partial["review_directory"] = output.name
                (output / "diagnostic.json").write_text(json.dumps({
                    "error": partial["active_review_error"],
                    "detail": partial.get("active_review_error_detail"),
                }, ensure_ascii=False, indent=2) + "\n")
    partial["reviewer_sha256"] = reviewer_sha
    partial["support_sha256"] = support_sha
    write(attempt / "frontend-review.json", partial)
    return partial


def review_series(run, *, active=True):
    attempts = set()
    ledger = Path(run) / "episodes.jsonl"
    if not ledger.is_file():
        return []
    rows = []
    for line in ledger.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("family") != "frontend" or entry.get("mode") != "live" or not entry.get("attempt"):
            continue
        if entry.get("agent_started") is False and entry.get("model_requests") == 0:
            continue
        path = Path(entry["attempt"])
        if not path.is_absolute():
            path = ROOT / path
        if path in attempts or not (path / "settings.json").is_file():
            continue
        attempts.add(path)
        archive_ready = (path / "session.tar.gz").is_file() and (path / "session.json").is_file()
        receipt_path = path / "frontend-review.json"
        if receipt_path.is_file():
            receipt = read(receipt_path)
            if receipt.get("source") == "archived_build_browser" and receipt.get("browser_returncode") == 0:
                rows.append((str(path), receipt["functional_review"]))
                continue
            if not active or not archive_ready:
                rows.append((str(path), receipt["functional_review"]))
                continue
        result = review(path, active=active)
        rows.append((str(path), result["functional_review"]))
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("attempt", type=Path, nargs="?")
    parser.add_argument("--series", type=Path, help="Review archived frontend attempts from a live run")
    parser.add_argument("--saved-only", action="store_true")
    parser.add_argument("--inside", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if (args.attempt is None) == (args.series is None) or args.inside and args.attempt is None:
        parser.error("Pass one attempt or --series")
    if args.inside:
        inner(args.attempt)
    elif args.series is not None:
        print(json.dumps(review_series(args.series, active=not args.saved_only), ensure_ascii=False, indent=2))
    else:
        result = review(args.attempt, active=not args.saved_only)
        print(json.dumps({k: result[k] for k in ("source", "functional_review", "passed", "failed", "unverified")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
