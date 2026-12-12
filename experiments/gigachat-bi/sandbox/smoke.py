"""Check the private network, expected services, and a fresh gVisor filesystem."""
import json
import os
from pathlib import Path
import socket
import urllib.request


def post(url, payload, headers):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers)
    with urllib.request.urlopen(req, timeout=10) as response:
        body = response.read().decode()
        if response.headers.get_content_type() == "text/event-stream":
            messages = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: {")]
            return messages[-1] if messages else {}
        return json.loads(body) if body.strip() else {}


def main():
    release = os.uname().release
    if "gvisor" not in release.lower():
        raise RuntimeError("Unexpected guest kernel: " + release)
    routes = Path("/proc/net/route").read_text().splitlines()[1:]
    if any(route.split()[1] == "00000000" for route in routes):
        raise RuntimeError("The trial unexpectedly has a default route")
    host_workspace = os.environ.get("HOST_WORKSPACE", "/workspace")
    for path in ("/var/run/docker.sock", "/run/podman/podman.sock", host_workspace):
        if Path(path).exists():
            raise RuntimeError("Unexpected host path visible: " + path)
    for name in ("db", "gigachat-bi-db-1"):
        try:
            socket.getaddrinfo(name, 5432)
        except socket.gaierror:
            continue
        raise RuntimeError("Superset's database name unexpectedly resolves")
    mcp = "http://superset-mcp:5008/mcp"
    h = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    init = post(mcp, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                           "clientInfo": {"name": "sandbox-smoke", "version": "1"}}}, h)
    if init["result"]["serverInfo"]["name"] != "Superset MCP Server":
        raise RuntimeError("Unexpected MCP server")
    h["MCP-Protocol-Version"] = init["result"]["protocolVersion"]
    post(mcp, {"jsonrpc": "2.0", "method": "notifications/initialized"}, h)
    response = post(mcp, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
        "name": "call_tool", "arguments": {"name": "list_dashboards", "arguments": {"request": {}}}
    }}, h)
    data = json.loads(response["result"]["content"][0]["text"])
    if "payments-overview" not in [d["slug"] for d in data["dashboards"]]:
        raise RuntimeError("Analyst cannot discover the dashboard")
    print(json.dumps({"gvisor": release, "default_route": False, "dashboard": "payments-overview"}))


if __name__ == "__main__":
    main()
