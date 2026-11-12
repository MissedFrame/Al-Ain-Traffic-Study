"""Validate frozen inputs without starting training or decoding the final test."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from training_tools.cli import main

if __name__ == '__main__':
    raise SystemExit(main('check'))
