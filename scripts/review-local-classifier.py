"""Run the offline local classifier with the isolated CPU training environment."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from training_tools.local_review import main

if __name__ == '__main__':
    raise SystemExit(main())
