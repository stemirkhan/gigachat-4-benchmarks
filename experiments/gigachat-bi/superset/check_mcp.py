"""Check the lab's advertised MCP schemas and a neutral read-only query."""

import asyncio
import json

from jsonschema import validate
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def call(session, name, arguments):
    response = await session.call_tool(name, arguments)
    text = response.content[0].text
    if response.isError or text.startswith("Error:"):
        raise RuntimeError(f"{name} failed: {text}")
    return json.loads(text)


async def discover_and_call(session, name, request):
    found = await call(session, "search_tools", {"query": name})
    matching = [tool for tool in found if tool["name"] == name]
    if len(matching) != 1:
        raise RuntimeError(f"Tool search did not identify {name}")
    schema = matching[0].get("inputSchema", {})
    fields = schema.get("properties", {}).get("request", {}).get("properties", {})
    if "request" not in schema.get("required", []) or not request.keys() <= fields.keys():
        raise RuntimeError(f"Incomplete input schema for {name}: expected request fields {list(request)}")
    arguments = {"request": request}
    validate(arguments, schema)
    return await call(session, "call_tool", {"name": name, "arguments": arguments})


async def check():
    # The container may be running while its MCP process is still importing Superset.
    while True:
        try:
            _, writer = await asyncio.open_connection("127.0.0.1", 5008)
            writer.close()
            await writer.wait_closed()
            break
        except ConnectionRefusedError:
            await asyncio.sleep(0.5)
    async with streamable_http_client("http://127.0.0.1:5008/mcp") as (reader, writer, _):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            databases = await discover_and_call(session, "list_databases", {
                "search": "Finance", "select_columns": ["id", "database_name", "allow_dml"],
            })
            finance = [db for db in databases["databases"] if db["database_name"] == "Finance"]
            if len(finance) != 1:
                raise RuntimeError("The analyst must see a single database named Finance")
            if finance[0].get("allow_dml") is not False:
                raise RuntimeError("DML must be disabled for the Finance connection")
            result = await discover_and_call(session, "execute_sql", {
                "database_id": finance[0]["id"],
                "sql": "SELECT 6 * 7 AS product",
                "force_refresh": True,
            })
            expected = [{"product": 42}]
            if result.get("success") is not True or result.get("rows") != expected:
                raise RuntimeError(f"Unexpected calibration result: {result.get('error') or result.get('rows')}")
            print(json.dumps({"database": "Finance", "allow_dml": finance[0]["allow_dml"],
                              "schemas": ["list_databases", "execute_sql"],
                              "rows": result["rows"]}))


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(check(), timeout=30))
