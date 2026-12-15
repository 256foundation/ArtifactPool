"""Command-line catalog builder backed by a read-only Electrum server."""

from __future__ import annotations

import argparse
import math
from pathlib import Path
import sys

from .catalog import ElectrumCatalogSource, build_catalog_from_source
from .electrum import ElectrumClient, ElectrumError


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="artifact-catalog",
        description="Build a verified historical replay catalog from Electrum.",
    )
    parser.add_argument("--electrum-server", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument(
        "--start-height",
        type=int,
        required=True,
        help="first block height to include in the catalog snapshot",
    )
    parser.add_argument("--end-height", type=int)
    parser.add_argument("--nonce-byte-max", type=int, default=4)
    parser.add_argument("--max-artifacts", type=int)
    parser.add_argument("--electrum-timeout", type=float, default=30.0)
    parser.add_argument(
        "--electrum-tls",
        action="store_true",
        help="connect to the Electrum server with TLS (default port 50002)",
    )
    return parser


def report_progress(scan: dict[str, int]) -> None:
    scanned = scan["scanned_headers"]
    if scanned == 1 or scanned % 2016 == 0:
        print(f"Scanned {scanned} headers, kept {scan['artifact_count']} artifacts", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.start_height < 0:
        parser.error("--start-height cannot be negative")
    if args.max_artifacts is not None and args.max_artifacts <= 0:
        parser.error("--max-artifacts must be positive")
    if not math.isfinite(args.electrum_timeout) or args.electrum_timeout <= 0:
        parser.error("--electrum-timeout must be a finite positive number")
    try:
        with ElectrumClient(
            args.electrum_server,
            use_ssl=args.electrum_tls,
            timeout=args.electrum_timeout,
        ) as client:
            source = ElectrumCatalogSource(client)
            tip = source.tip()
            tip_height = tip["height"]
            end_height = tip_height if args.end_height is None else args.end_height
            if end_height > tip_height:
                parser.error(
                    f"--end-height cannot exceed the observed tip {tip_height}"
                )
            if end_height < args.start_height:
                parser.error("--end-height cannot be lower than --start-height")
            sys.stderr.write(
                f"Observed Electrum tip {tip_height} "
                f"(timestamp {tip['timestamp']}); "
                f"building snapshot {args.start_height}..{end_height}\n"
            )
            path = build_catalog_from_source(
                source,
                output_dir=args.output_dir,
                start_height=args.start_height,
                end_height=end_height,
                nonce_byte_max=args.nonce_byte_max,
                max_artifacts=args.max_artifacts,
                progress=report_progress,
            )
        sys.stdout.write(str(path) + "\n")
    except (ElectrumError, OSError, ValueError, KeyError) as error:
        parser.exit(1, f"artifact-catalog: error: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
