"""Token binding: only tokens of the allowed OIDC clients get in."""

import os
import sys
import tempfile

import httpx
import pytest
from starlette.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "signal-mcp-server"))
# never start the receive loop or touch /data in tests
os.environ["SIGNAL_DISABLE_RECEIVER"] = "1"
os.environ["SIGNAL_DB_PATH"] = os.path.join(tempfile.mkdtemp(), "signal.db")

import main as srv  # noqa: E402
from oidc_guard import (  # noqa: E402
    allowed_client_ids,
    check_introspection,
    looks_like_non_access_token,
)

OWN = frozenset({"own-mcp"})


def test_default_is_own_client_only():
    assert allowed_client_ids("own-mcp") == OWN
    assert allowed_client_ids("own-mcp", " ") == OWN


def test_explicit_list_replaces_default():
    assert allowed_client_ids("own-mcp", "a, b,,") == frozenset({"a", "b"})


@pytest.mark.parametrize(
    "data",
    [
        {"active": True, "client_id": "other-app"},  # foreign client
        {"active": True},  # field missing
        {"active": True, "client_id": ""},
        {"active": True, "client_id": ["own-mcp"]},  # wrong type
        {"active": False, "client_id": "own-mcp"},
        {"active": "true", "client_id": "own-mcp"},  # not a real boolean
        {"active": True, "client_id": "own-mcp", "token_use": "refresh_token"},
        ["active"],
        None,
    ],
)
def test_denied(data):
    ok, _ = check_introspection(data, OWN)
    assert ok is False


def test_own_client_accepted():
    assert check_introspection({"active": True, "client_id": "own-mcp"}, OWN) == (True, "ok")
    ok, _ = check_introspection(
        {"active": True, "client_id": "own-mcp", "token_use": "access_token"}, OWN
    )
    assert ok is True


def test_empty_allow_list_denies():
    ok, _ = check_introspection({"active": True, "client_id": "own-mcp"}, frozenset())
    assert ok is False


def test_refresh_token_prefix():
    assert looks_like_non_access_token("authelia_rt_abc")
    assert not looks_like_non_access_token("authelia_at_abc")


# --- wiring: the HTTP gate really uses the check -------------------------------

ISSUER_ANSWERS = {
    "tok-own": (200, {"active": True, "client_id": "own-mcp"}),
    "tok-foreign": (200, {"active": True, "client_id": "photo-app"}),
    "tok-nofield": (200, {"active": True}),
    "tok-inactive": (200, {"active": False}),
    "tok-error": (500, {"active": True, "client_id": "own-mcp"}),
}
ENV_NAMES = (
    "MCP_API_KEY",
    "OIDC_INTROSPECTION_URL",
    "OIDC_CLIENT_ID",
    "OIDC_CLIENT_SECRET",
    "OIDC_ALLOWED_CLIENT_IDS",
    "ALLOW_NO_AUTH",
)
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "1"},
    },
}
HEADERS = {"Accept": "application/json, text/event-stream"}


def _build_app(monkeypatch, **env):
    """Build the Starlette app of _run_sse without starting a server."""
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    captured = {}
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda a, **kw: captured.setdefault("app", a))
    srv._run_sse()
    return captured["app"]


def _fake_issuer(monkeypatch, seen):
    async def post(self, url, data=None, auth=None, timeout=None, **kw):
        seen.append(dict(data))
        status, body = ISSUER_ANSWERS.get(data["token"], (200, {"active": False}))
        return httpx.Response(status, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", post)


OIDC = {
    "OIDC_INTROSPECTION_URL": "https://issuer.example/introspect",
    "OIDC_CLIENT_ID": "own-mcp",
    "OIDC_CLIENT_SECRET": "s3cret",
}


def _headers(token):
    return HEADERS if token is None else {**HEADERS, "Authorization": f"Bearer {token}"}


def _call(client, token, path="/mcp"):
    return client.post(path, json=INIT, headers=_headers(token))


def test_http_gate(monkeypatch):
    app = _build_app(monkeypatch, MCP_API_KEY="static-key-for-tests", **OIDC)
    seen: list[dict] = []
    _fake_issuer(monkeypatch, seen)
    with TestClient(app) as client:
        for path in ("/mcp", "/sse"):
            assert _call(client, "tok-own", path).status_code == 200
            assert _call(client, "static-key-for-tests", path).status_code == 200
            for bad in ("tok-foreign", "tok-nofield", "tok-inactive", "tok-error"):
                assert _call(client, bad, path).status_code == 401, bad
        # refresh tokens never reach the issuer
        before = len(seen)
        assert _call(client, "authelia_rt_xyz").status_code == 401
        assert len(seen) == before
        assert _call(client, None).status_code == 401
        # classic SSE: stream and message endpoint use the same gate
        for token in (None, "tok-foreign"):
            assert client.get("/sse", headers=_headers(token)).status_code == 401
            assert _call(client, token, "/messages/").status_code == 401
    assert all(d.get("token_type_hint") == "access_token" for d in seen)


def test_empty_static_key_goes_through_oidc(monkeypatch):
    app = _build_app(monkeypatch, MCP_API_KEY="", **OIDC)
    seen: list[dict] = []
    _fake_issuer(monkeypatch, seen)
    with TestClient(app) as client:
        assert _call(client, None).status_code == 401
        assert _call(client, "").status_code == 401
        assert _call(client, "tok-own").status_code == 200
        assert _call(client, "tok-foreign").status_code == 401
