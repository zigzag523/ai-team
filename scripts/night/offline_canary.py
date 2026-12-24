#!/usr/bin/env python3
"""Offline canary for the NIGHT QA runner.

Run this with the runner's private sitecustomize directory on PYTHONPATH.  It
proves two things and exits 0 only if both hold:

1. the socket guard is installed in this process and a direct connection to a
   public IP is rejected with NetworkAccessDenied (proxies are bypassed, so a
   dead proxy cannot fake a pass);
2. loopback still works, so the guard is not blocking the test fixtures that
   legitimately use a local server.

Any other outcome (guard missing, connection unexpectedly succeeds, loopback
blocked, unexpected error) exits 1.  The runner treats a non-zero exit as a
failed stage: an unverifiable offline mode is not a PASS.
"""

from __future__ import annotations

import http.client
import json
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PUBLIC_IP = "1.1.1.1"
PUBLIC_PORT = 443


def guard_installed() -> bool:
    connect = getattr(socket.socket, "connect", None)
    return getattr(connect, "__module__", "") == "network_guard"


def external_blocked() -> tuple[bool, str]:
    sock = None
    try:
        sock = socket.create_connection((PUBLIC_IP, PUBLIC_PORT), timeout=3)
    except Exception as exc:  # noqa: BLE001 - reported verbatim
        is_guard_error = (
            type(exc).__name__ == "NetworkAccessDenied"
            and getattr(exc, "__module__", "") == "network_guard"
        )
        if is_guard_error:
            return True, f"blocked as expected: {exc}"
        return False, f"unexpected error while connecting to {PUBLIC_IP}: {exc!r} (guard not proven)"
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:  # noqa: BLE001
                pass
    return False, f"connected to {PUBLIC_IP}:{PUBLIC_PORT} despite offline mode"


def loopback_ok() -> tuple[bool, str]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # noqa: ARG002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        conn.request("GET", "/")
        response = conn.getresponse()
        body = response.read()
        conn.close()
        if response.status == 200 and body == b"ok":
            return True, "loopback fixture reachable"
        return False, f"loopback fixture returned {response.status} {body!r}"
    except Exception as exc:  # noqa: BLE001
        return False, f"loopback fixture failed: {exc!r}"
    finally:
        server.shutdown()
        server.server_close()


def main() -> int:
    installed = guard_installed()
    blocked, external_detail = external_blocked()
    local, local_detail = loopback_ok()
    result = {
        "guard_installed": installed,
        "external_blocked": blocked,
        "loopback_ok": local,
        "external_detail": external_detail,
        "loopback_detail": local_detail,
        "ok": bool(installed and blocked and local),
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())