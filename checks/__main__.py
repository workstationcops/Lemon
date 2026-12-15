"""Allow running `python -m checks` to execute the unified quality gate."""

import sys

from checks.gate import main

if __name__ == "__main__":
    sys.exit(main())
