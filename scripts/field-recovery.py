"""Reconcile operator-staged field recordings while the field service is stopped."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend/src"))
from traffic_api.field_recovery import main


if __name__ == "__main__":
    raise SystemExit(main())
