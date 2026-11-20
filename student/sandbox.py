"""Source-checkout entry point; runs without installing the local package."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent / 'src'))
from agent_smith.sandbox.cli import main

if __name__ == '__main__':
    raise SystemExit(main())
