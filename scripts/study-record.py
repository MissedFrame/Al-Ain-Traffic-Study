"""Explicit operator recorder: no camera or inference starts during API startup."""
import sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/'backend'/'src')]
from traffic_api.study_recorder import main

if __name__=='__main__':
    raise SystemExit(main())
