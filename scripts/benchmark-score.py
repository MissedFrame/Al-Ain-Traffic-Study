"""Score stored classifier predictions against human track labels."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from classifier_benchmark.scoring import main

if __name__ == '__main__':
    raise SystemExit(main())
