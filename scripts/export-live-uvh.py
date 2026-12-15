"""Export provisional live classes for a single closed host session."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'backend/src')]
from traffic_api.live_uvh_export import main

if __name__ == '__main__':
    raise SystemExit(main())
