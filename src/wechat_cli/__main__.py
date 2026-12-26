"""Module entry point for ``python -m wechat_cli``."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
