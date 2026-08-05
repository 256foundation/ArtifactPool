"""Print persistent artifactPool miner statistics."""

from __future__ import annotations

import argparse
from pathlib import Path

from .tracking import render_summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="artifact-stats")
    parser.add_argument("--database", type=Path, required=True)
    args = parser.parse_args(argv)
    print(render_summary(args.database))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
