import os

from superset.mcp_service.mcp_config import MCP_TOOL_SEARCH_CONFIG as _SEARCH_DEFAULTS

SECRET_KEY = os.environ["SUPERSET_SECRET_KEY"]
SQLALCHEMY_DATABASE_URI = "postgresql+psycopg2://superset_meta:{}@db:5432/superset".format(
    os.environ["META_PASSWORD"]
)
MCP_AUTH_ENABLED = False
MCP_DEV_USERNAME = "analyst"
MCP_TOOL_SEARCH_CONFIG = {
    **_SEARCH_DEFAULTS,
    "include_schemas": True,
    "compact_schemas": False,
}
SUPERSET_WEBSERVER_PORT = 8088
WEBDRIVER_BASEURL = "http://web:8088/"
WEBDRIVER_BASEURL_USER_FRIENDLY = "http://127.0.0.1:18088/"
