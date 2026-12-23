#!/usr/bin/env bash
set -euo pipefail
PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ ! -f "$PROJECT_ROOT/.env" ]]; then
    echo "Missing $PROJECT_ROOT/.env: copy .env.example and set a local password first." >&2
    exit 1
fi
# The Windows-authored .env.example carries CRLF endings, which would leave a
# carriage return inside values such as the database name.
set -a
source <(sed 's/\r$//' "$PROJECT_ROOT/.env")
set +a
# The Windows launcher (scripts/run-python.py) puts the repository root on the
# import path; the API imports top-level packages such as dataset_tools.
export PYTHONPATH="$PROJECT_ROOT${PYTHONPATH:+:$PYTHONPATH}"
