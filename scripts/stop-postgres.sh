#!/usr/bin/env bash
set -euo pipefail
docker stop alain-traffic-postgres >/dev/null
echo "PostgreSQL stopped. Data is kept in the alain-traffic-pgdata volume."
