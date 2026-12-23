#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/load-env.sh"

CONTAINER_NAME=alain-traffic-postgres
VOLUME_NAME=alain-traffic-pgdata

if [[ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER_NAME" 2>/dev/null)" == "true" ]]; then
    echo "PostgreSQL is already running."
elif docker inspect "$CONTAINER_NAME" >/dev/null 2>&1; then
    docker start "$CONTAINER_NAME" >/dev/null
else
    # PostgreSQL 18 images keep data in a versioned subdirectory, so the volume
    # mounts at /var/lib/postgresql rather than the pre-18 .../data path.
    docker run -d --name "$CONTAINER_NAME" --restart unless-stopped \
        -e POSTGRES_DB="$POSTGRES_DB" -e POSTGRES_USER="$POSTGRES_USER" \
        -e POSTGRES_PASSWORD="$POSTGRES_PASSWORD" -e TZ=Asia/Dubai \
        -p 127.0.0.1:5432:5432 -v "$VOLUME_NAME":/var/lib/postgresql \
        postgres:18-alpine >/dev/null
fi

for attempt in $(seq 1 30); do
    if docker exec "$CONTAINER_NAME" pg_isready -q -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"; then
        echo "PostgreSQL is accepting connections on 127.0.0.1:5432."
        exit 0
    fi
    sleep 1
done
echo "PostgreSQL did not become ready; see: docker logs $CONTAINER_NAME" >&2
exit 1
