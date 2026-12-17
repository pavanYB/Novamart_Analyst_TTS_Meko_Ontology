#!/usr/bin/env bash
# Start YugabyteDB (if needed) and the comparison chatbot on http://localhost:8080
set -euo pipefail
cd "$(dirname "$0")"
YB=./yugabyte-2026.1.3.2/bin/yugabyted
if ! nc -z 127.0.0.1 5433 2>/dev/null; then
  "$YB" start --base_dir="$PWD/ybdata" >/dev/null &
  until nc -z 127.0.0.1 5433 2>/dev/null; do sleep 2; done
fi
echo "YugabyteDB up (YSQL :5433, UI http://localhost:15433)"
exec .venv/bin/uvicorn app.server:app --port 8080
