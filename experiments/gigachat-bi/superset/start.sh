#!/bin/sh
set -eu
cd "$(dirname "$0")"
mkdir -p .work
chmod 700 .work
python3 - <<'PY'
import os
from pathlib import Path
import secrets
p = Path(".work/stand.env")
if not p.exists():
    with p.open("x") as f:
        os.fchmod(f.fileno(), 0o600)
        for name in ("PG_PASSWORD", "META_PASSWORD", "READER_PASSWORD",
                     "SUPERSET_SECRET_KEY", "ADMIN_PASSWORD", "ANALYST_PASSWORD"):
            print(f"{name}={secrets.token_hex(24)}", file=f)
credentials = dict(line.split("=", 1) for line in p.read_text().splitlines())
out = Path(".work/analyst-login.txt")
with open(out, "w", opener=lambda path, flags: os.open(path, flags, 0o600)) as f:
    print("Login: analyst", file=f)
    print("Password:", credentials["ANALYST_PASSWORD"], file=f)
PY
exec docker compose --env-file .work/stand.env up -d --build
