"""Bounded health probes. These never request or open a camera stream."""
import json
import logging
import socket
from urllib.error import HTTPError, URLError
from urllib.request import urlopen
from urllib.parse import urlsplit

from sqlalchemy import text

from traffic_api.database import engine
from traffic_api.settings import settings

logger = logging.getLogger(__name__)


def check_database() -> dict:
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return {"status": "ok", "detail": "Database connection available"}
    except Exception as exc:
        logger.warning("Database health unavailable (%s)", type(exc).__name__)
        return {"status": "error", "detail": "Database unavailable; check PostgreSQL is running"}


def check_relay() -> dict:
    try:
        with urlopen(settings.mediamtx_api_url.rstrip("/") + "/v3/paths/list", timeout=1.5) as response:
            data = json.loads(response.read(1024 * 1024))
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise ValueError("Unexpected relay response")
        path = next((item for item in data["items"] if item.get("name") == settings.camera_stream_path), {})
        return {
            "status": "ok",
            "detail": "Media relay available",
            "stream_ready": bool(path.get("available", path.get("ready", False))),
        }
    except (HTTPError, URLError, TimeoutError, OSError, ValueError):
        return {
            "status": "error",
            "detail": "Media relay unavailable; check MediaMTX and its local control API",
            "stream_ready": False,
        }


def relay_available() -> bool:
    target = urlsplit(settings.camera_publish_url)
    try:
        with socket.create_connection((target.hostname or "127.0.0.1", target.port or 8554), timeout=0.5):
            return True
    except OSError:
        return False

