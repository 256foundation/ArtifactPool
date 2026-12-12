from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import unittest

from artifactpool.catalog import CATALOG_SCHEMA, CATALOG_VERSION


ROOT = Path(__file__).parents[1]
ARTIFACT = ROOT / "artifacts" / "block-845484.json"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _read_until(stream, needle: str) -> str:
    lines: list[str] = []
    while True:
        line = stream.readline()
        if not line:
            raise AssertionError(
                f"process exited before logging {needle!r}; output:\n{''.join(lines)}"
            )
        lines.append(line)
        if needle in line:
            return "".join(lines)


@unittest.skipUnless(
    os.name == "posix" and hasattr(signal, "SIGTERM"),
    "POSIX SIGTERM required",
)
class ServerCliSignalTests(unittest.TestCase):
    def _spawn(self, extra_args: list[str]) -> subprocess.Popen[str]:
        env = dict(os.environ)
        pythonpath = str(ROOT / "src")
        if env.get("PYTHONPATH"):
            pythonpath = f"{pythonpath}{os.pathsep}{env['PYTHONPATH']}"
        env["PYTHONPATH"] = pythonpath
        env["PYTHONUNBUFFERED"] = "1"
        return subprocess.Popen(
            [sys.executable, "-m", "artifactpool.server_cli", *extra_args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )

    def test_sigterm_stops_server_and_dashboard_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            temp = Path(temporary)
            stratum_port = _free_port()
            dashboard_port = _free_port()
            proc = self._spawn(
                [
                    "--artifact",
                    str(ARTIFACT),
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(stratum_port),
                    "--dashboard-host",
                    "127.0.0.1",
                    "--dashboard-port",
                    str(dashboard_port),
                    "--web-config",
                    str(temp / "operator.json"),
                ]
            )
            try:
                assert proc.stderr is not None
                _read_until(proc.stderr, "dashboard listening on")
                proc.send_signal(signal.SIGTERM)
                _, rest_err = proc.communicate(timeout=5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)

            self.assertEqual(0, proc.returncode, rest_err)
            self.assertIn("artifactPool stopped", rest_err)

    def test_sigterm_stops_catalog_once_mode_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            temp = Path(temporary)
            doc = json.loads(ARTIFACT.read_text(encoding="utf-8"))
            catalog_path = temp / "catalog.json"
            catalog_path.write_text(
                json.dumps(
                    {
                        "schema": CATALOG_SCHEMA,
                        "schema_version": CATALOG_VERSION,
                        "artifacts": [
                            {
                                "path": str(ARTIFACT),
                                "height": doc["block"]["height"],
                                "hash": doc["block"]["hash"],
                                "ntime": doc["block"]["header"]["ntime"],
                                "nonce": doc["block"]["header"]["nonce_hex"],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            proc = self._spawn(
                [
                    "--catalog",
                    str(catalog_path),
                    "--catalog-mode",
                    "once",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(_free_port()),
                    "--no-dashboard",
                ]
            )
            try:
                assert proc.stderr is not None
                _read_until(proc.stderr, "artifactPool listening on")
                proc.send_signal(signal.SIGTERM)
                _, rest_err = proc.communicate(timeout=5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)

            self.assertEqual(0, proc.returncode, rest_err)
            self.assertIn("artifactPool stopped", rest_err)


if __name__ == "__main__":
    unittest.main()
