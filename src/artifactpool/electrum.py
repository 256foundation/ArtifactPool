"""Minimal read-only Electrum protocol 1.4 client for artifact imports."""

from __future__ import annotations

from dataclasses import dataclass
import json
import socket
import ssl
from typing import Any, BinaryIO

from . import __version__


MAINNET_GENESIS_HASH = "000000000019d6689c085ae165831e934ff763ae46a2a6c172b3f1b60a8ce26f"
MAX_RESPONSE_SIZE = 8 * 1024 * 1024


class ElectrumError(RuntimeError):
    """Raised when an Electrum server is unavailable or returns invalid data."""


@dataclass(frozen=True)
class ElectrumArtifactData:
    height: int
    header_hex: str
    coinbase_txid: str
    coinbase_tx_hex: str
    merkle_branch_txids: list[str]


def parse_server_address(server: str, *, use_ssl: bool) -> tuple[str, int]:
    if not server or any(c.isspace() or c in "/?#@\\" for c in server):
        raise ElectrumError("invalid Electrum host")
    default_port = 50002 if use_ssl else 50001
    if server.startswith("["):
        closing = server.find("]")
        if closing < 0:
            raise ElectrumError("malformed bracketed IPv6 Electrum address")
        host = server[1:closing]
        suffix = server[closing + 1 :]
        if not host:
            raise ElectrumError("missing Electrum host")
        if not suffix:
            return host, default_port
        if not suffix.startswith(":"):
            raise ElectrumError("malformed Electrum server address")
        port_text = suffix[1:]
    elif server.count(":") == 1:
        host, port_text = server.rsplit(":", 1)
    else:
        return server, default_port

    try:
        port = int(port_text)
    except ValueError as error:
        raise ElectrumError(f"invalid Electrum port {port_text!r}") from error
    if not host or not 1 <= port <= 65535:
        raise ElectrumError("invalid Electrum server host or port")
    return host, port


class ElectrumClient:
    def __init__(
        self,
        server: str,
        *,
        use_ssl: bool = False,
        verify_tls: bool = True,
        timeout: float = 30.0,
    ):
        self.host, self.port = parse_server_address(server, use_ssl=use_ssl)
        self.use_ssl = use_ssl
        self.verify_tls = verify_tls
        self.timeout = timeout
        self._socket: socket.socket | None = None
        self._stream: BinaryIO | None = None
        self._next_id = 1

    def __enter__(self) -> "ElectrumClient":
        try:
            connection = socket.create_connection(
                (self.host, self.port), timeout=self.timeout
            )
            self._socket = connection
            connection.settimeout(self.timeout)
            if self.use_ssl:
                context = ssl.create_default_context()
                if not self.verify_tls:
                    context.check_hostname = False
                    context.verify_mode = ssl.CERT_NONE
                connection = context.wrap_socket(
                    connection,
                    server_hostname=self.host if self.verify_tls else None,
                )
            self._socket = connection
            self._stream = connection.makefile("rb")
            return self
        except (OSError, ssl.SSLError) as error:
            self.close()
            raise ElectrumError(
                f"unable to connect to Electrum server {self.host}:{self.port}: {error}"
            ) from error

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        if self._stream is not None:
            try:
                self._stream.close()
            except OSError:
                pass
            self._stream = None
        if self._socket is not None:
            try:
                self._socket.close()
            except OSError:
                pass
            self._socket = None

    def call(self, method: str, *params: Any) -> Any:
        if self._stream is None or self._socket is None:
            raise ElectrumError("Electrum client is not connected")
        request_id = self._next_id
        self._next_id += 1
        request = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": list(params),
            },
            separators=(",", ":"),
        ).encode("utf-8") + b"\n"

        try:
            self._socket.sendall(request)
            for _ in range(100):
                response_line = self._stream.readline(MAX_RESPONSE_SIZE + 1)
                if not response_line:
                    raise ElectrumError(
                        f"Electrum server closed the connection during {method}"
                    )
                if len(response_line) > MAX_RESPONSE_SIZE or not response_line.endswith(b"\n"):
                    raise ElectrumError(
                        f"Electrum response to {method} exceeded size limit"
                    )
                try:
                    response = json.loads(response_line)
                except (json.JSONDecodeError, UnicodeDecodeError) as error:
                    raise ElectrumError(
                        f"Electrum response to {method} was invalid JSON"
                    ) from error
                if isinstance(response, dict) and response.get("id") == request_id:
                    break
                if isinstance(response, dict) and response.get("id") is None:
                    continue
                raise ElectrumError(
                    f"Electrum response to {method} has the wrong request ID"
                )
            else:
                raise ElectrumError(
                    f"Electrum response to {method} was hidden by too many notifications"
                )
        except OSError as error:
            raise ElectrumError(f"Electrum request {method} failed: {error}") from error
        if response.get("error") is not None:
            raise ElectrumError(f"Electrum {method} failed: {response['error']}")
        if "result" not in response:
            raise ElectrumError(f"Electrum response to {method} has no result")
        return response["result"]

    def negotiate(self) -> str:
        version_result = self.call("server.version", f"artifactPool/{__version__}", "1.4")
        if (
            not isinstance(version_result, list)
            or len(version_result) != 2
            or version_result[1] != "1.4"
        ):
            raise ElectrumError(
                f"Electrum server did not negotiate protocol 1.4: {version_result!r}"
            )
        features = self.call("server.features")
        if not isinstance(features, dict):
            raise ElectrumError("Electrum server.features result was not an object")
        if features.get("genesis_hash") != MAINNET_GENESIS_HASH:
            raise ElectrumError(
                "Electrum server is not serving Bitcoin mainnet or reported an unknown genesis hash"
            )
        return str(version_result[0])

    def artifact_data(self, height: int, *, header_hex: str | None = None) -> ElectrumArtifactData:
        if height < 0:
            raise ElectrumError("block height cannot be negative")
        if header_hex is None:
            header_hex = self.call("blockchain.block.header", height)
        position = self.call(
            "blockchain.transaction.id_from_pos", height, 0, True
        )
        if not isinstance(header_hex, str):
            raise ElectrumError("Electrum block header result was not hex")
        if not isinstance(position, dict):
            raise ElectrumError("Electrum position-zero result was not an object")
        # ElectrumX specifies ``tx_hash``; electrs 0.11 uses ``tx_id``.
        coinbase_txid = position.get("tx_hash", position.get("tx_id"))
        branch = position.get("merkle")
        if not isinstance(coinbase_txid, str) or not isinstance(branch, list):
            raise ElectrumError("Electrum position-zero result is missing TXID or Merkle branch")
        if not all(isinstance(item, str) for item in branch):
            raise ElectrumError("Electrum Merkle branch contains a non-string item")
        coinbase_tx_hex = self.call(
            "blockchain.transaction.get", coinbase_txid, False
        )
        if not isinstance(coinbase_tx_hex, str):
            raise ElectrumError("Electrum raw coinbase result was not hex")
        return ElectrumArtifactData(
            height=height,
            header_hex=header_hex,
            coinbase_txid=coinbase_txid,
            coinbase_tx_hex=coinbase_tx_hex,
            merkle_branch_txids=branch,
        )
