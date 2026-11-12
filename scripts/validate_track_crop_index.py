"""Explicit local P2 annotation command; no camera or model imports."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dataset_tools.annotation_cli import main

if __name__ == '__main__':
    raise SystemExit(main('validate'))
