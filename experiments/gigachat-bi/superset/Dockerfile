FROM apache/superset:6.1.0
USER root
RUN uv pip install --python /app/.venv/bin/python "apache-superset[fastmcp]==6.1.0" "psycopg2-binary>=2.9,<3"
USER superset
