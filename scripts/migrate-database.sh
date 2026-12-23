#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/load-env.sh"
cd "$PROJECT_ROOT/backend"
uv run --frozen alembic upgrade head
uv run --frozen alembic current
