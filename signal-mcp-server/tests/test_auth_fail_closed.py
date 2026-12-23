"""The HTTP server must refuse to start without auth and must check every configured kind."""

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CMD = [sys.executable, str(ROOT / "main.py")]
KEY = "k" * 64
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "1"},
    },
}


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _spawn(tmp_path, port, **extra):
    drop = ("MCP_API_KEY", "ALLOW_NO_AUTH")
    env = {k: v for k, v in os.environ.items() if k not in drop and not k.startswith("OIDC_")}
    env.update({"MCP_TRANSPORT": "sse", "PORT": str(port), "PYTHONPATH": str(ROOT / "src")})
    env.update({"SIGNAL_DISABLE_RECEIVER": "true", "SIGNAL_DB_PATH": str(tmp_path / "signal.db")})
    env.update(extra)
    # cwd=tmp_path: no local .env file is picked up
    return subprocess.Popen(
        CMD, cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )


def _status(port, auth=None):
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if auth is not None:
        headers["Authorization"] = auth
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/sse", json.dumps(INIT).encode(), headers, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code


@pytest.fixture
def server(tmp_path):
    procs = []

    def start(**extra):
        port = _free_port()
        proc = _spawn(tmp_path, port, **extra)
        procs.append(proc)
        for _ in range(300):
            if proc.poll() is not None:
                pytest.fail(f"server exited: {proc.stdout.read()}")
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                return port
            except OSError:
                time.sleep(0.1)
        pytest.fail("server did not start")

    yield start
    for proc in procs:
        proc.kill()
        proc.wait()
        proc.stdout.close()


@pytest.fixture
def introspection():
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            good = "token=good" in body.split("&")
            out = json.dumps({"active": good, "client_id": "c"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}/"
    httpd.shutdown()
    httpd.server_close()


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"MCP_API_KEY": ""},
        {"OIDC_INTROSPECTION_URL": "http://127.0.0.1:9/", "OIDC_CLIENT_ID": "x"},
    ],
    ids=["unset", "empty", "oidc-without-secret"],
)
def test_refuses_to_start_without_auth(tmp_path, extra):
    proc = _spawn(tmp_path, _free_port(), **extra)
    try:
        out, _ = proc.communicate(timeout=60)
    finally:
        proc.kill()
    assert proc.returncode != 0
    assert "refusing to start" in out


def test_static_key_only(server):
    port = server(MCP_API_KEY=KEY)
    assert _status(port) == 401
    assert _status(port, "Bearer wrong") == 401
    assert _status(port, f"Bearer {KEY}") == 200


def test_oidc_only(server, introspection):
    port = server(
        OIDC_INTROSPECTION_URL=introspection, OIDC_CLIENT_ID="c", OIDC_CLIENT_SECRET="s"
    )
    assert _status(port) == 401
    assert _status(port, "Bearer ") == 401
    assert _status(port, "Bearer bad") == 401
    assert _status(port, "Bearer good") == 200


def test_allow_no_auth_is_explicit(server):
    assert _status(server(ALLOW_NO_AUTH="true")) == 200
