"""Command-line interface for deterministic artifact imports."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from .electrum import ElectrumClient, ElectrumError
from .importer import ArtifactImportError, import_electrum_data, import_raw_block
from .rpc import BitcoinRPC, BitcoinRPCError


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="artifact-import",
        description=(
            "Import and independently verify a historical Bitcoin block as a "
            "self-contained artifactPool replay artifact."
        ),
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--raw-file", type=Path, help="file containing serialized block hex")
    source.add_argument(
        "--stdin",
        action="store_true",
        help="read serialized block hex from standard input",
    )
    source.add_argument(
        "--rpc-url",
        metavar="URL",
        help="Bitcoin Core JSON-RPC URL, for example http://bitcoin-node.example:8332",
    )
    source.add_argument(
        "--electrum-server",
        metavar="HOST[:PORT]",
        help="Electrum protocol 1.4 server, for example electrum.example:50001",
    )
    parser.add_argument(
        "--block",
        help="block height or hash; Electrum imports require a height",
    )
    parser.add_argument(
        "--height",
        type=int,
        help="optional block height metadata for --raw-file or --stdin",
    )
    parser.add_argument(
        "--rpc-cookie",
        type=Path,
        help="Bitcoin Core .cookie file (overrides RPC environment credentials)",
    )
    parser.add_argument(
        "--rpc-timeout",
        type=float,
        default=30.0,
        help="RPC timeout in seconds (default: 30)",
    )
    parser.add_argument(
        "--electrum-ssl",
        action="store_true",
        help="use TLS for Electrum (default port changes from 50001 to 50002)",
    )
    parser.add_argument(
        "--electrum-insecure",
        action="store_true",
        help="disable Electrum TLS certificate verification (requires --electrum-ssl)",
    )
    parser.add_argument(
        "--electrum-timeout",
        type=float,
        default=30.0,
        help="Electrum timeout in seconds (default: 30)",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        help="write artifact JSON to this file instead of standard output",
    )
    return parser


def _decode_hex(text: str, source: str) -> bytes:
    compact = "".join(text.split())
    if not compact:
        raise ArtifactImportError(f"{source} did not contain block hex")
    try:
        return bytes.fromhex(compact)
    except ValueError as error:
        raise ArtifactImportError(f"{source} contains malformed hex") from error


def _load_input(
    args: argparse.Namespace,
) -> tuple[bytes | dict[str, object], int | None]:
    if args.raw_file is not None:
        try:
            text = args.raw_file.read_text(encoding="ascii")
        except OSError as error:
            raise ArtifactImportError(f"unable to read {args.raw_file}: {error}") from error
        return _decode_hex(text, str(args.raw_file)), args.height

    if args.stdin:
        return _decode_hex(sys.stdin.read(), "standard input"), args.height

    if args.block is None:
        raise ArtifactImportError("--block is required with a network source")
    if args.height is not None:
        raise ArtifactImportError("--height is only valid with --raw-file or --stdin")

    if args.electrum_server is not None:
        if not args.block.isdigit():
            raise ArtifactImportError("Electrum imports require a numeric block height")
        if args.electrum_insecure and not args.electrum_ssl:
            raise ArtifactImportError("--electrum-insecure requires --electrum-ssl")
        with ElectrumClient(
            args.electrum_server,
            use_ssl=args.electrum_ssl,
            verify_tls=not args.electrum_insecure,
            timeout=args.electrum_timeout,
        ) as electrum:
            electrum.negotiate()
            data = electrum.artifact_data(int(args.block))
        artifact = import_electrum_data(
            header_hex=data.header_hex,
            coinbase_tx_hex=data.coinbase_tx_hex,
            coinbase_txid=data.coinbase_txid,
            merkle_branch_txids=data.merkle_branch_txids,
            height=data.height,
        )
        return artifact, None

    rpc = BitcoinRPC(
        args.rpc_url,
        username=os.environ.get("BITCOIN_RPC_USER"),
        password=os.environ.get("BITCOIN_RPC_PASSWORD"),
        cookie_path=args.rpc_cookie,
        timeout=args.rpc_timeout,
    )
    return rpc.raw_block(args.block)


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)

    try:
        loaded, height = _load_input(args)
        artifact = (
            loaded
            if isinstance(loaded, dict)
            else import_raw_block(loaded, height=height)
        )
        rendered = json.dumps(artifact, indent=2, sort_keys=True) + "\n"
        if args.output is None:
            sys.stdout.write(rendered)
        else:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(rendered, encoding="utf-8")
            sys.stderr.write(
                f"Imported verified block {artifact['block']['hash']} "
                f"to {args.output}\n"
            )
    except (ArtifactImportError, BitcoinRPCError, ElectrumError) as error:
        parser.exit(1, f"artifact-import: error: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
