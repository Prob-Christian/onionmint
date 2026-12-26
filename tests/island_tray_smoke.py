"""Verify the built Tray binary's real loopback completion hook without sending desktop input."""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import subprocess
import threading
from uuid import uuid4


def smoke(binary: Path, runtime: str | None = None, goal: str = "click it") -> None:
    calls = []
    run_id = uuid4().hex

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers["Content-Length"])
            if n < 1 or n > 65536:
                self.send_error(400)
                return
            calls.append((self.path, json.loads(self.rfile.read(n))))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    if not binary.is_file():
        raise FileNotFoundError(binary)
    with HTTPServer(("127.0.0.1", 0), Receiver) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            command = [str(binary.resolve()), "--island-copilot", goal, "auto", "0", "0", str(server.server_port)]
            subprocess.run(([runtime] if runtime else []) + command, check=True, timeout=16,
                           env={**os.environ, "ONIONMINT_ISLAND_RUN": run_id})
        finally:
            server.shutdown()
            thread.join(1)
    if len(calls) != 1 or calls[0][0] != "/hook/done":
        raise AssertionError("Expected one completion hook without any steps or permissions")
    result = calls[0][1]
    if result.get("run_id") != run_id or result.get("outcome") != "clarify" or not result.get("summary"):
        raise AssertionError("Missing or uncorrelated clarification response")
    print("Passed. Tray returned a matching clarification without attempting input.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime", help="Optional managed runtime for an isolated compatibility test")
    parser.add_argument("--binary", default="dist/OnionMintTray.exe", type=Path)
    args = parser.parse_args()
    for phrase in ("click it", "Hey, Island, stop!", "Scratch that.", "Please hold on"):
        smoke(args.binary, args.runtime, phrase)
