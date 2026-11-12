"""Freeze only a complete reviewed dataset; never collect or infer labels."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dataset_tools.cli import main

if __name__ == '__main__':
    raise SystemExit(main('freeze'))
