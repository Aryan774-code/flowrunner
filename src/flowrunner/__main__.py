"""Allow ``python -m flowrunner`` as an alternative to the console script."""

from flowrunner.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
