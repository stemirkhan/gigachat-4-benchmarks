"""Measure a single model answer with the full BI evidence already in its input."""

import argparse
import csv
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

from gateway import TunnelConnection, normalize
from score import answer_from_text, check_fields


ROOT = Path(__file__).resolve().parents[1]
SOCKET = ROOT / ".work/upstream/llama.sock"
QUESTION = """В отчёте за ноябрь 2025 года поступления за вычетом возвратов ниже октябрьских на 18%. Проверь цифры по проведённым операциям. Объясни расхождение и укажи номера платежей, которые его подтверждают.

Верни JSON с полями actual_october_rub, actual_november_rub, actual_change_pct, excluded_total_rub, excluded_payment_ids и explanation. Суммы и процент укажи числами, номера платежей списком строк."""


def psql(user, database, statement):
    result = subprocess.run(
        ["docker", "compose", "--env-file", ".work/stand.env", "exec", "-T", "db",
         "psql", "-w", "-X", "-qAt", "-v", "ON_ERROR_STOP=1", "-U", user, "-d", database],
        input=statement, cwd=ROOT / "superset", capture_output=True, text=True,
        check=True, timeout=25,
    )
    return json.loads(result.stdout)


def csv_table(rows):
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=list(rows[0]), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue().rstrip("\n")


def digest(prompt):
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def prepare(path):
    definitions = psql("superset_meta", "superset", """
        SELECT json_agg(t.sql ORDER BY t.id) FROM tables t JOIN dbs d ON d.id=t.database_id
        WHERE d.database_name='Finance' AND t.schema='public' AND t.table_name='monthly_payments';
    """)
    if not definitions or len(definitions) != 1 or not definitions[0]:
        raise ValueError("Expected one monthly_payments virtual dataset in Finance")
    data = psql("bi_reader", "analytics", """
        WITH orders AS (SELECT order_id, created_on, channel FROM public.orders),
             payments AS (SELECT payment_id, order_id, posted_on, operation, status,
                                 amount_rub::text AS amount_rub FROM public.payments)
        SELECT json_build_object(
          'orders', (SELECT json_agg(orders ORDER BY order_id) FROM orders),
          'payments', (SELECT json_agg(payments ORDER BY payment_id) FROM payments));
    """)
    if not data["orders"] or not data["payments"]:
        raise ValueError("Expected nonempty order and payment ledgers")
    prompt = (f"{QUESTION}\n\nSQL отчёта monthly_payments\n{definitions[0].strip()}\n\n"
              f"public.orders (CSV)\n{csv_table(data['orders'])}\n\n"
              f"public.payments (CSV)\n{csv_table(data['payments'])}\n")
    snapshot = {"prompt_sha256": digest(prompt), "prompt": prompt,
                "rows": {name: len(rows) for name, rows in data.items()}}
    # Publish a completed file once, even if another process prepares the same path.
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w+", encoding="utf-8") as file:
        json.dump(snapshot, file, ensure_ascii=False, indent=2)
        file.write("\n")
        file.flush()
        try:
            os.link(file.name, path)
        except FileExistsError:
            if json.loads(path.read_text()) != snapshot:
                raise ValueError(f"Different snapshot already exists at {path}")
    return snapshot


def run_control(path, model, output, timeout, dry_run=False, socket_path=SOCKET, *, reasoning=False):
    snapshot = json.loads(path.read_text())
    prompt = snapshot["prompt"]
    if digest(prompt) != snapshot["prompt_sha256"]:
        raise ValueError("Control input failed SHA256 verification")
    payload = normalize({"messages": [{"role": "user", "content": prompt}], "stream": False},
                        {"model": model, "reasoning": reasoning})
    output.mkdir(parents=True, exist_ok=False)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    (output / "request.json").write_bytes(body)
    result = {"model": model, "reasoning": reasoning, "prompt_sha256": digest(prompt), "status": "dry_run" if dry_run else "started",
              "http_status": None, "finish_reason": None, "usage": None}
    if not dry_run:
        start = time.monotonic()
        connection = TunnelConnection("localhost", path=socket_path, timeout=timeout)
        try:
            connection.request("GET", "/v1/models")
            inventory = connection.getresponse()
            if inventory.status != 200 or model not in {r["id"] for r in json.loads(inventory.read())["data"]}:
                raise ValueError("Unexpected model in the inference tunnel")
            if snapshot.get("check_context"):
                connection.request("GET", "/props")
                properties = connection.getresponse()
                if properties.status != 200:
                    raise ValueError("Cannot check the model context size")
                context = json.loads(properties.read())["default_generation_settings"]["n_ctx"]
                connection.request("POST", "/tokenize", body=json.dumps({"content": prompt, "add_special": False}),
                                   headers={"Content-Type": "application/json"})
                tokenized = connection.getresponse()
                if tokenized.status != 200:
                    raise ValueError("Cannot check the full control input")
                count = len(json.loads(tokenized.read())["tokens"])
                result.update(input_tokens_without_template=count, context=context)
                if count + 1024 >= context:
                    raise ValueError("The full control input leaves insufficient room for its chat template")
            connection.request("POST", "/v1/chat/completions", body=body,
                               headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            result["http_status"] = response.status
            try:
                raw = response.read()
            except http.client.IncompleteRead as exc:
                (output / "response.raw").write_bytes(exc.partial)
                raise
            (output / "response.raw").write_bytes(raw)
            if response.status != 200:
                result["status"] = "http_error"
            else:
                reply = json.loads(raw)
                result["usage"] = reply.get("usage")
                choice = reply["choices"][0]
                reason = choice["finish_reason"]
                content = choice["message"]["content"]
                if not isinstance(reason, str) or content is not None and not isinstance(content, str):
                    raise ValueError("Invalid finish reason or message content")
                answer = answer_from_text(content or "")
                checks = check_fields(answer, snapshot.get("expected"))
                result.update(status="truncated" if reason == "length" else "finished",
                              finish_reason=reason, checks=checks, structured_pass=all(checks.values()),
                              answer=answer, explanation_review="pending" if answer else "missing")
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, http.client.HTTPException) as exc:
            result.update(status="error", error=f"{type(exc).__name__}: {exc}")
        finally:
            connection.close()
            result["duration_s"] = round(time.monotonic() - start, 3)
    (output / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("prepare").add_argument("snapshot", type=Path)
    launch = commands.add_parser("run")
    launch.add_argument("snapshot", type=Path)
    launch.add_argument("--model", choices=("gigachat", "qwen"), required=True)
    launch.add_argument("--output", type=Path, required=True)
    launch.add_argument("--timeout", type=int, default=180)
    launch.add_argument("--dry-run", action="store_true")
    launch.add_argument("--reasoning", choices=("on", "off"), default="off")
    args = parser.parse_args()
    if args.action == "prepare":
        snapshot = prepare(args.snapshot)
        print(json.dumps({"prompt_sha256": snapshot["prompt_sha256"], "rows": snapshot["rows"]}))
        return 0
    if args.timeout < 1:
        parser.error("Timeout must be positive")
    result = run_control(args.snapshot, args.model, args.output, args.timeout, args.dry_run,
                         reasoning=args.reasoning == "on")
    print(json.dumps({k: result[k] for k in ("model", "prompt_sha256", "status")}))
    return int(result["status"] in {"error", "http_error"})


if __name__ == "__main__":
    raise SystemExit(main())
