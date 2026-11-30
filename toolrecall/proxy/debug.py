"""``toolrecall debug`` — minimal HTTP demo server for trying the cache by hand.

Four GET endpoints on ``127.0.0.1:8574`` that call the daemon over its normal
transport: ``/read?path=`` (``cached_read``; relative paths resolve against the
server's cwd), ``/term?cmd=`` (``cached_terminal``, subject to the terminal
policy), ``/stats`` and ``/health``. For demos and manual testing only; agents
use the MCP bridge, the shim or the forward proxy.
"""

import http.server
import json
import logging
import os
import sys

from toolrecall.proxy.server import ThreadedHTTPServer
from toolrecall.transport import TransportClient

log = logging.getLogger("toolrecall.proxy")

# ─── Debug/Demo Server ──────────────────────────────
# Minimal HTTP server for quick speed demos and debugging.
# 4 endpoints: /read, /term, /stats, /health
# Not a full bridge — just curl-friendly cache access.


class DebugHandler(http.server.BaseHTTPRequestHandler):
    """Minimal HTTP handler for debugging and demos — 4 endpoints."""

    def __init__(self, *args, **kwargs):
        self._client = TransportClient()
        super().__init__(*args, **kwargs)

    def do_GET(self):
        from urllib.parse import urlparse, parse_qs

        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)
        q = {k: v[0] if v else "" for k, v in params.items()}

        try:
            if path == "/read":
                p = q.get("path", "")
                if not p:
                    result = {"error": "Missing 'path' param"}
                else:
                    # Resolve against THIS server's cwd: the docs advertise a
                    # relative argument (curl .../read?path=README.md), and the
                    # daemon would otherwise open it against its OWN cwd and
                    # serve whatever it happened to have there.
                    result = self._client.send(
                        {
                            "cmd": "cached_read",
                            "path": os.path.abspath(os.path.expanduser(p)),
                        }
                    )

            elif path == "/term":
                c = q.get("cmd", "")
                if not c:
                    result = {"error": "Missing 'cmd' param"}
                else:
                    result = self._client.send(
                        {"cmd": "cached_terminal", "command": c, "cwd": os.getcwd()}
                    )

            elif path == "/stats":
                result = self._client.send({"cmd": "cache_status"})

            elif path == "/health":
                ping = self._client.send({"cmd": "ping"})
                if ping.get("error") == "daemon_unavailable":
                    self.send_response(503)
                    result = {"status": "error", "daemon": "not running"}
                else:
                    self.send_response(200)
                    result = {"status": "ok"}

            else:
                self.send_response(404)
                result = {"error": f"Unknown: {path}"}

            if "error" in result and path != "/health":
                self.send_response(500 if result["error"] != "daemon_unavailable" else 503)

            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(result).encode())

        except Exception as e:
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": str(e)}).encode())

    def log_message(self, format, *args):
        log.debug("DebugServer: " + format, *args)


def run_debug_server(bind: str = "127.0.0.1", port: int = 8574):
    """Start minimal debug/demo server on localhost (:8574).

    Endpoints:
      GET /read?path=X   -> cached_read
      GET /term?cmd=X    -> cached_terminal
      GET /stats         -> cache statistics
      GET /health        -> daemon status
    """
    try:
        server = ThreadedHTTPServer((bind, port), DebugHandler)
        actual_port = server.server_port
    except OSError as e:
        if e.errno == 98:
            log.error("Port %d already in use", port)
            return
        raise

    print(f"ToolRecall Debug Server on http://{bind}:{actual_port}")
    log.info("Endpoints: GET /read?path=  GET /term?cmd=  GET /stats  GET /health")
    sys.stdout.flush()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Shutting down.")
