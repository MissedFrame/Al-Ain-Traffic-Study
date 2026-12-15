"""Create a separate, verified local recording evidence package."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'backend/src')]

from traffic_api.recording_evidence import main

if __name__ == '__main__':
    main(ROOT)
