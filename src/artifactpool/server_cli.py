"""Command-line entry point for the artifactPool Stratum V1 server."""

from __future__ import annotations

import argparse
import asyncio
from ipaddress import ip_address
import logging
import math
import re
import signal
import sqlite3
from pathlib import Path

from . import __version__
from .catalog import load_catalog
from .dashboard import DashboardServer, DashboardState, miner_endpoint
from .operator import Operator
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


def _miner_host(value: str) -> str:
    host = value[1:-1] if value.startswith("[") and value.endswith("]") else value
    try:
        address = ip_address(host)
    except ValueError:
        if len(host) > 253 or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.?", host):
            raise argparse.ArgumentTypeError("enter a miner-facing hostname or IP without a port")
    else:
        if address.is_unspecified:
            raise argparse.ArgumentTypeError("enter a miner-facing address, not a wildcard")
        scope = getattr(address, "scope_id", None)
        if scope and not re.fullmatch(r"[A-Za-z0-9_.-]+", scope):
            raise argparse.ArgumentTypeError("invalid IPv6 interface name")
    return host


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="artifact-pool",
        description="Serve a verified historical Bitcoin artifact over Stratum V1.",
    )
    parser.add_argument("--version", action="version", version=f"artifactPool {__version__}")
    sources = parser.add_mutually_exclusive_group()
    sources.add_argument(
        "--artifact",
        type=Path,
        default=Path("artifacts/block-845484.json"),
        help="verified artifact JSON (default: artifacts/block-845484.json)",
    )
    sources.add_argument(
        "--catalog",
        type=Path,
        help="catalog JSON to rotate instead of serving one artifact",
    )
    sources.add_argument(
        "--empty-catalog",
        action="store_true",
        help="wait for a web-built catalog when no saved catalog is active",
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
        "--miner-host",
        type=_miner_host,
        help="hostname or IP to display as the Stratum address in the dashboard",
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
        help="SQLite stats database (default with dashboard: var/artifactpool-stats.sqlite3)",
    )
    parser.add_argument(
        "--dashboard-host",
        default="127.0.0.1",
        help="dashboard address (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--dashboard-port",
        type=int,
        default=8080,
        help="HTTP dashboard port (default: 8080)",
    )
    parser.add_argument(
        "--web-config",
        type=Path,
        default=Path("var/operator.json"),
        help="dashboard settings and active catalog selection (default: var/operator.json)",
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
    fallback_artifacts: list[ReplayArtifact],
    tracker: ArtifactTracker | None,
    operator: Operator | None,
) -> None:
    managed = operator.active_artifacts() if operator else None
    artifacts = managed or fallback_artifacts
    rotating = managed is not None or args.catalog is not None
    server = StratumServer(
        artifacts,
        difficulty=args.difficulty,
        version_mask=0xE000 if managed else args.version_mask,
        version_bits_mode="bip310" if managed else args.version_bits_mode,
        rotation_seconds=args.rotation_seconds if rotating else 0,
        advance_on_rediscovery=(
            rotating and not args.no_advance_on_rediscovery
        ),
        loop_catalog=args.catalog_mode == "loop",
        tracker=tracker,
    )
    if operator is not None:
        operator.bind(
            server, fallback_artifacts,
            rotation_seconds=args.rotation_seconds,
            advance_on_rediscovery=not args.no_advance_on_rediscovery,
            fallback_rotation=args.rotation_seconds if args.catalog is not None else 0,
            fallback_version_mask=args.version_mask,
            fallback_version_bits_mode=args.version_bits_mode,
        )
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    terminated = False
    sigterm_registered = False

    def _on_sigterm() -> None:
        nonlocal terminated, sigterm_registered
        terminated = True
        sigterm_registered = False
        loop.remove_signal_handler(signal.SIGTERM)
        if task is not None:
            task.cancel()

    if hasattr(signal, "SIGTERM"):
        try:
            loop.add_signal_handler(signal.SIGTERM, _on_sigterm)
            sigterm_registered = True
        except (NotImplementedError, ValueError, RuntimeError):
            pass

    listener = None
    dashboard = None
    dashboard_host = args.dashboard_host
    try:
        listener = await server.start(args.host, args.port)
        if not args.no_dashboard:
            endpoint = miner_endpoint(listener, args.miner_host)
            dashboard = DashboardServer(
                DashboardState(server, artifacts, tracker, endpoint=endpoint), operator
            )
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
            artifacts[0].height if artifacts else None,
            args.difficulty,
            server.version_mask,
            server.version_bits_mode,
            args.rotation_seconds if rotating else 0,
            server.runtime_status()["catalog_mode"],
        )
        if not args.no_dashboard:
            logging.getLogger("artifactpool").info(
                "dashboard listening on http://%s:%s",
                dashboard_host,
                args.dashboard_port,
            )
        if args.catalog_mode == "once" and (rotating or operator is not None):
            await server.wait_catalog_complete()
            logging.getLogger("artifactpool").info(
                "catalog complete; stopping after %s artifacts",
                len(server.artifacts),
            )
        else:
            await asyncio.Event().wait()
    except asyncio.CancelledError:
        if not terminated:
            raise
        raise KeyboardInterrupt from None
    finally:
        if sigterm_registered:
            loop.remove_signal_handler(signal.SIGTERM)
        if dashboard is not None:
            await dashboard.stop()
        if listener is not None:
            await server.stop()


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.empty_catalog and args.no_dashboard:
        parser.error("--empty-catalog requires the dashboard")
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if args.difficulty <= 0:
        parser.error("--difficulty must be positive")
    if not math.isfinite(args.rotation_seconds) or args.rotation_seconds <= 0:
        parser.error("--rotation-seconds must be finite and positive")
    if not 1 <= args.dashboard_port <= 65535:
        parser.error("--dashboard-port must be between 1 and 65535")
    if not args.no_dashboard and args.dashboard_port == args.port and (
        args.dashboard_host == args.host or args.host in ("0.0.0.0", "::")
    ):
        parser.error("Stratum and dashboard ports must differ")

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        if args.empty_catalog:
            artifacts = []
        elif args.catalog is None:
            artifacts = [ReplayArtifact.load(args.artifact)]
        else:
            artifacts = load_catalog(args.catalog).load_artifacts()
    except (ReplayArtifactError, ValueError) as error:
        parser.exit(1, f"artifact-pool: error: {error}\n")

    tracker = None
    try:
        operator = None if args.no_dashboard else Operator(args.web_config)
        stats_path = args.stats_db
        if stats_path is None and operator is not None:
            stats_path = args.web_config.parent / "artifactpool-stats.sqlite3"
        if stats_path is not None:
            tracker = ArtifactTracker(stats_path)
        asyncio.run(_serve(args, artifacts, tracker, operator))
    except KeyboardInterrupt:
        logging.getLogger("artifactpool").info("artifactPool stopped")
    except (ValueError, sqlite3.Error) as error:
        parser.exit(1, f"artifact-pool: error: {error}\n")
    except OSError as error:
        parser.exit(1, f"artifact-pool: error: {error}\n")
    finally:
        if tracker is not None:
            tracker.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
