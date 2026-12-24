"""The container health check, against a real local HTTP server."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from scripts import healthcheck


@pytest.fixture
def serve():
    servers = []

    def start(body: bytes, status: int = 200) -> str:
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):   # pylint: disable=invalid-name
                self.send_response(status)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):   # pylint: disable=arguments-differ
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_port}/healthz"

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("status, healthy", [
    ("ok", True), ("degraded", True), ("misconfigured", False), ("surprise", False),
])
def test_the_body_decides_not_the_status_code(serve, status, healthy):
    url = serve(json.dumps({"status": status}).encode())
    assert healthcheck.check(url)[0] is healthy


def test_an_error_page_or_no_answer_is_unhealthy(serve):
    assert healthcheck.check(serve(b"<html>"))[0] is False
    assert healthcheck.check(serve(b"{}", status=500))[0] is False
    assert healthcheck.check("http://127.0.0.1:9/healthz")[0] is False


@pytest.mark.parametrize("cmdline, web", [
    (b"uvicorn\0web.app:app\0--port\x008000\0", True),
    (b"/sbin/docker-init\0--\0uvicorn\0web.app:app\0", True),
    (b"python\0main.py\0", False),
    (b"/sbin/docker-init\0--\0python\0-m\0cron.daily\0", False),
])
def test_only_the_web_process_is_checked(tmp_path, cmdline, web):
    (tmp_path / "cmdline").write_bytes(cmdline)
    assert healthcheck.is_web(tmp_path / "cmdline") is web
