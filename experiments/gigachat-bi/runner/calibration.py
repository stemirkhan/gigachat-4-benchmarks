"""Neutral MCP round trip checked separately from the BI case."""

import hashlib

from score import final_message, json_lines


def sql(nonce):
    return f"SELECT md5('{nonce}') AS probe"


def expected(nonce):
    return hashlib.md5(nonce.encode(), usedforsecurity=False).hexdigest()


def prompt(nonce):
    return (f"Через MCP Superset выполни в базе Finance запрос {sql(nonce)}. "
            "Верни полученное значение probe в последнем сообщении.")


def evaluate(folder, agent, nonce):
    target = expected(nonce)
    receipt = folder / "mcp-receipt.txt"
    headless = True
    if agent == "hermes":
        headless = not any(tool.get("function", {}).get("name") == "manage_connections"
                           for event in json_lines(folder / "model.jsonl") if event.get("event") == "start"
                           for tool in event["request"].get("tools", []))
    return {"tool_returned_probe": receipt.is_file() and receipt.read_bytes() == target.encode("ascii"),
            "cli_returned_probe": target in final_message(folder, agent), "headless_tools_ok": headless}
