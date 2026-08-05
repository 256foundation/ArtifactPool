"""Command-line entry point for the artifactPool Stratum V1 server."""

from __future__ import annotations

import argparse
import asyncio
import logging
from pathlib import Path

from .catalog import load_catalog
from .dashboard import DashboardServer, DashboardState
from .replay import ReplayArtifact, ReplayArtifactError
from .stratum import StratumServer
from .tracking import ArtifactTracker


def _version_mask(value: str) -> int:
    try:
        parsed = int(value, 16)
    except ValueError as error:
        raise argparse.ArgumentTypeError(
            "version mask must be hexadecimal"
        ) from error
    if not 0 <= parsed <= 0xFFFFFFFF:
        raise argparse.ArgumentTypeError("version mask must be a uint32")
    return parsed


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="artifact-pool",
        description="Serve a verified historical Bitcoin artifact over Stratum V1.",
    )
    parser.add_argument(
        "--artifact",
        type=Path,
        default=Path("artifacts/block-845484.json"),
        help="verified artifact JSON (default: artifacts/block-845484.json)",
    )
    parser.add_argument(
        "--catalog",
        type=Path,
        help="catalog JSON to rotate instead of serving one artifact",
    )
    parser.add_argument(
        "--host",
        default="0.0.0.0",
        help="address on which to listen (default: 0.0.0.0)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=3333,
        help="Stratum TCP port (default: 3333)",
    )
    parser.add_argument(
        "--difficulty",
        type=int,
        default=256,
        help="positive integer share difficulty (default: 256)",
    )
    parser.add_argument(
        "--version-mask",
        type=_version_mask,
        default=0,
        metavar="HEX",
        help=(
            "BIP310 version-rolling mask; 00000000 is strict replay "
            "(default: 00000000)"
        ),
    )
    parser.add_argument(
        "--version-bits-mode",
        choices=("bip310", "bitaxe"),
        default="bip310",
        help=(
            "submitted version-bits semantics; use bitaxe for stock "
            "ESP-Miner OR/delta behavior (default: bip310)"
        ),
    )
    parser.add_argument(
        "--rotation-seconds",
        type=float,
        default=10.0,
        help="catalog job timeout in seconds (default: 10)",
    )
    parser.add_argument(
        "--catalog-mode",
        choices=("loop", "once"),
        default="loop",
        help=(
            "after the final catalog artifact, wrap to the beginning or stop "
            "the process (default: loop)"
        ),
    )
    parser.add_argument(
        "--no-advance-on-rediscovery",
        action="store_true",
        help="wait for the rotation timeout after an artifact is found",
    )
    parser.add_argument(
        "--stats-db",
        type=Path,
        help="SQLite database for persistent miner/artifact statistics",
    )
    parser.add_argument(
        "--dashboard-host",
        help="dashboard address (default: same as --host)",
    )
    parser.add_argument(
        "--dashboard-port",
        type=int,
        default=8080,
        help="HTTP dashboard port (default: 8080)",
    )
    parser.add_argument(
        "--no-dashboard",
        action="store_true",
        help="disable the HTTP dashboard",
    )
    parser.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        default="INFO",
        help="logging verbosity (default: INFO)",
    )
    return parser


async def _serve(
    args: argparse.Namespace,
    artifacts: list[ReplayArtifact],
    tracker: ArtifactTracker | None,
) -> None:
    rotating = args.catalog is not None
    server = StratumServer(
        artifacts,
        difficulty=args.difficulty,
        version_mask=args.version_mask,
        version_bits_mode=args.version_bits_mode,
        rotation_seconds=args.rotation_seconds if rotating else 0,
        advance_on_rediscovery=(
            rotating and not args.no_advance_on_rediscovery
        ),
        loop_catalog=args.catalog_mode == "loop",
        tracker=tracker,
    )
    listener = await server.start(args.host, args.port)
    dashboard = DashboardServer(DashboardState(server, artifacts, tracker))
    dashboard_host = args.dashboard_host or args.host
    try:
        if not args.no_dashboard:
            await dashboard.start(dashboard_host, args.dashboard_port)
        addresses = ", ".join(
            str(sock.getsockname()) for sock in listener.sockets or []
        )
        logging.getLogger("artifactpool").info(
            "artifactPool listening on %s artifacts=%s first_height=%s "
            "difficulty=%s version_mask=%08x version_bits_mode=%s rotation=%ss "
            "catalog_mode=%s",
            addresses,
            len(artifacts),
            artifacts[0].height,
            args.difficulty,
            args.version_mask,
            args.version_bits_mode,
            args.rotation_seconds if rotating else 0,
            args.catalog_mode if rotating else "single-artifact",
        )
        if not args.no_dashboard:
            logging.getLogger("artifactpool").info(
                "dashboard listening on http://%s:%s",
                dashboard_host,
                args.dashboard_port,
            )
        async with listener:
            if rotating and args.catalog_mode == "once":
                await server.wait_catalog_complete()
                logging.getLogger("artifactpool").info(
                    "catalog complete; stopping after %s artifacts",
                    len(artifacts),
                )
            else:
                await listener.serve_forever()
    finally:
        await dashboard.stop()
        await server.stop()


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if args.difficulty <= 0:
        parser.error("--difficulty must be positive")
    if args.rotation_seconds <= 0:
        parser.error("--rotation-seconds must be positive")
    if not 1 <= args.dashboard_port <= 65535:
        parser.error("--dashboard-port must be between 1 and 65535")
    if not args.no_dashboard and args.dashboard_port == args.port and (
        args.dashboard_host is None or args.dashboard_host == args.host
    ):
        parser.error("Stratum and dashboard ports must differ")

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        if args.catalog is None:
            artifacts = [ReplayArtifact.load(args.artifact)]
        else:
            artifacts = load_catalog(args.catalog).load_artifacts()
    except (ReplayArtifactError, ValueError) as error:
        parser.exit(1, f"artifact-pool: error: {error}\n")

    tracker = ArtifactTracker(args.stats_db) if args.stats_db is not None else None

    try:
        asyncio.run(_serve(args, artifacts, tracker))
    except KeyboardInterrupt:
        logging.getLogger("artifactpool").info("artifactPool stopped")
    except ValueError as error:
        parser.exit(1, f"artifact-pool: error: {error}\n")
    except OSError as error:
        parser.exit(1, f"artifact-pool: error: unable to listen: {error}\n")
    finally:
        if tracker is not None:
            tracker.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
