#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/load-env.sh"
cd "$PROJECT_ROOT/backend"
api_arguments=(traffic_api.main:app --app-dir src --host 127.0.0.1 --port 8000 --no-access-log)
if [[ "${1:-}" == "--reload" ]]; then
    api_arguments+=(--reload --reload-dir src)
fi
exec uv run --frozen uvicorn "${api_arguments[@]}"
