"""Allow ``PYTHONPATH=src python3 -m uid_radar ...``."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
