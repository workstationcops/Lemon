"""Allow `python -m checks.evals` invocation."""

import sys

from checks.evals.runner import main

if __name__ == "__main__":
    sys.exit(main())
