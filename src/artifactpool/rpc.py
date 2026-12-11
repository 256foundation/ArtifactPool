"""Small Bitcoin Core JSON-RPC client used by the artifact importer."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


class BitcoinRPCError(RuntimeError):
    """Raised when Bitcoin Core cannot be reached or rejects an RPC call."""


class _NoRPCRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A node endpoint may be authenticated. Keep credentials on that endpoint.
        return None


class BitcoinRPC:
    def __init__(
        self,
        url: str,
        *,
        username: str | None = None,
        password: str | None = None,
        cookie_path: Path | None = None,
        timeout: float = 30.0,
    ):
        self.url = url.rstrip("/") + "/"
        self.timeout = timeout
        self._opener = build_opener(_NoRPCRedirect())

        if cookie_path is not None:
            try:
                cookie = cookie_path.expanduser().read_text(encoding="utf-8").strip()
            except OSError as error:
                raise BitcoinRPCError(f"unable to read RPC cookie {cookie_path}: {error}") from error
            if ":" not in cookie:
                raise BitcoinRPCError(f"RPC cookie {cookie_path} is malformed")
            username, password = cookie.split(":", 1)

        self.authorization: str | None = None
        if username is not None or password is not None:
            if username is None or password is None:
                raise BitcoinRPCError("both RPC username and password are required")
            encoded = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
            self.authorization = f"Basic {encoded}"

    def call(self, method: str, *params: Any) -> Any:
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": "artifactPool-importer",
                "method": method,
                "params": list(params),
            }
        ).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.authorization:
            headers["Authorization"] = self.authorization
        request = Request(self.url, data=body, headers=headers, method="POST")

        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                payload = json.load(response)
        except HTTPError as error:
            if error.code == 401:
                detail = "authentication failed; provide RPC credentials or a cookie"
            elif error.code == 403:
                detail = (
                    "the RPC server refused this client address; use an "
                    "SSH/bitcoin-cli pipe or explicitly allow the client address"
                )
            else:
                detail = f"HTTP {error.code} {error.reason}"
            raise BitcoinRPCError(f"Bitcoin RPC {method} failed: {detail}") from error
        except URLError as error:
            raise BitcoinRPCError(f"unable to reach Bitcoin RPC at {self.url}: {error.reason}") from error
        except (json.JSONDecodeError, OSError) as error:
            raise BitcoinRPCError(f"invalid response from Bitcoin RPC: {error}") from error

        if not isinstance(payload, dict):
            raise BitcoinRPCError("Bitcoin RPC response was not an object")
        if payload.get("error") is not None:
            rpc_error = payload["error"]
            if isinstance(rpc_error, dict):
                raise BitcoinRPCError(
                    f"Bitcoin RPC {method} error {rpc_error.get('code')}: "
                    f"{rpc_error.get('message')}"
                )
            raise BitcoinRPCError(f"Bitcoin RPC {method} failed: {rpc_error}")
        if "result" not in payload:
            raise BitcoinRPCError("Bitcoin RPC response did not contain a result")
        return payload["result"]

    def raw_block(self, block: str | int) -> tuple[bytes, int | None]:
        height: int | None = None
        if isinstance(block, int) or (len(block) != 64 and block.isascii() and block.isdecimal()):
            height = int(block)
            block_hash = self.call("getblockhash", height)
        else:
            block_hash = str(block)

        raw_hex = self.call("getblock", block_hash, 0)
        if not isinstance(raw_hex, str):
            raise BitcoinRPCError("getblock verbosity 0 did not return hex")
        try:
            return bytes.fromhex(raw_hex), height
        except ValueError as error:
            raise BitcoinRPCError("getblock returned malformed hex") from error
