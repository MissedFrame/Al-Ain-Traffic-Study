"""Run the isolated, owner-managed field service in the backend environment."""

from pathlib import Path
import sys

root = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(root / "backend/src"), str(root)]
from traffic_api.field_service import main

if __name__ == "__main__":
    raise SystemExit(main())
