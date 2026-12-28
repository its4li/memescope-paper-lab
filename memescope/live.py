from __future__ import annotations

import sys

from memescope.collect import main as collect_main


def main(argv: list[str] | None = None) -> int:
    """Explicit live-data paper CLI alias.

    Usage: ``python -m memescope.live --live-data --paper [--scans N] [--quote]``.
    """

    args = list(sys.argv[1:] if argv is None else argv)
    if "--live-data" not in args:
        args.append("--live-data")
    if "--paper" not in args:
        args.append("--paper")
    return collect_main(args)


if __name__ == "__main__":
    sys.exit(main())
