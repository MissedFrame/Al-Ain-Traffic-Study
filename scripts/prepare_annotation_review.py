"""Prepare an explicit private copy with prior study judgments withheld."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dataset_tools.annotation_cli import main

if __name__ == '__main__':
    raise SystemExit(main('prepare-review'))
