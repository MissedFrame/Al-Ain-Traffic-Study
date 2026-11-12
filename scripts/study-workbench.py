"""Run local draft study tools using the project's existing Python environment."""
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from study_tools.cli import main

if __name__=='__main__':
    raise SystemExit(main())
