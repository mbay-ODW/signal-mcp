"""Interner Sendezugang: Empfänger auflösen, "bekannt" prüfen, nur nach Freigabe senden."""

import asyncio
import base64
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest
from test_auth_fail_closed import KEY, ROOT, _free_port, _spawn

sys.path.insert(0, str(ROOT))

import db  # noqa: E402
import main  # noqa: E402
import outbound  # noqa: E402

TOKEN = "t" * 40
UUID_A = "11111111-2222-3333-4444-555555555555"
UUID_B = "99999999-2222-3333-4444-555555555555"
INTERN = base64.b64encode(bytes(range(32))).decode()
FREMD = base64.b64encode(bytes(32)).decode()


def backend_id(intern):
    return "group." + base64.b64encode(intern.encode()).decode()


@pytest.fixture
def welt(tmp_path, monkeypatch):
    pfad = str(tmp_path / "signal.db")
    db.init_db(pfad)
    con = db.get_conn(pfad)
    for i, (chat, own) in enumerate([
        ("+491701111111", 1), (UUID_A, 1), ("+491703333333", 0), (f"group.{INTERN}", 1), (f"group.{FREMD}", 0),
    ]):  # fmt: skip
        ts = f"2026-12-01T10:00:0{i}+00:00"
        db.upsert_chat(con, chat, None if chat.startswith("group.") else f"Name {i}", chat.startswith("group."), ts)
        db.upsert_message(con, {"id": str(i), "chat_jid": chat, "timestamp": ts, "is_from_me": own, "content": "x"})
    con.commit()
    con.close()
    monkeypatch.setattr(db, "DB_PATH", pfad)
    monkeypatch.setattr(outbound.signal_backend, "SIGNAL_NUMBER", "+491700000000")
    kontakte = [{"number": "+491702222222", "uuid": UUID_A}, {"number": "", "uuid": UUID_B}]
    monkeypatch.setattr(outbound.signal_backend, "list_contacts", lambda: kontakte)
    monkeypatch.setattr(outbound.signal_backend, "list_groups", lambda: [{"id": backend_id(INTERN), "name": "Familie"}])
    gesendet = []

    class Antwort:
        status_code = 201

        def json(self):
            return {"timestamp": "1"}

    def post(url, json=None, **kw):
        gesendet.append(json)
        return Antwort()

    monkeypatch.setattr(outbound.requests, "post", post)
    return gesendet


@pytest.mark.parametrize("an,adresse,bekannt", [
    ("+49 170 1111111", "+491701111111", True),
    ("00491701111111", "+491701111111", True),
    ("+491702222222", "+491702222222", True),        # Chat läuft unter der uuid
    (UUID_A.upper(), "+491702222222", True),
    (UUID_B, UUID_B, False),
    ("+491703333333", "+491703333333", False),       # hat nur selbst geschrieben
    ("+491709999999", "+491709999999", False),
    (f"group.{INTERN}", f"group.{INTERN}", True),
    (backend_id(INTERN), f"group.{INTERN}", True),
    (f"group.{FREMD}", f"group.{FREMD}", False),
])  # fmt: skip
def test_bekannt(welt, an, adresse, bekannt):
    r = outbound.outbound({"recipient": an, "message": "x", "approved": []})
    assert r["status"] == "not_approved"
    (e,) = r["recipients"]
    assert (e["address"], e["known"]) == (adresse, bekannt)
    assert welt == []


@pytest.mark.parametrize("an", [
    "", "0170 1111111", "491701111111", "Oma", "u:oma.12", "oma.12", "group.", "group.abc", "group.%", "%",
    "+٤٩١٧٠١١١١١١١", "+491701111111,+491709999999",
])  # fmt: skip
def test_ungueltige_empfaenger(welt, an):
    with pytest.raises(outbound.OutboundError):
        outbound.resolve(an)


def test_gruppenname(welt):
    r = outbound.outbound({"recipient": f"group.{INTERN}", "message": "x"})
    assert r["recipients"][0]["name"] == "Familie"


def test_senden_nur_mit_passender_freigabe(welt):
    auftrag = {"recipient": "+491701111111", "message": "Hallo"}
    for falsch in ([], None, "+491701111111", ["+491702222222"], ["491701111111"]):
        assert outbound.outbound({**auftrag, "approved": falsch})["status"] == "not_approved"
    assert welt == []
    assert outbound.outbound({**auftrag, "approved": ["+491701111111"]})["status"] == "sent"
    assert welt == [{"number": "+491700000000", "recipients": ["+491701111111"], "message": "Hallo"}]


def test_gruppe_geht_an_die_backend_id(welt):
    adresse = f"group.{INTERN}"
    outbound.outbound({"recipient": adresse, "message": "x", "approved": [adresse]})
    assert welt[0]["recipients"] == [backend_id(INTERN)]


def test_datei(welt):
    datei = {"filename": "../../etc/Pl;a,n.pdf", "data_base64": base64.b64encode(b"%PDF").decode()}
    outbound.outbound({"recipient": "+491701111111", "file": datei, "approved": ["+491701111111"]})
    assert welt[0]["base64_attachments"] == ["data:application/pdf;filename=Plan.pdf;base64,JVBERg=="]


@pytest.mark.parametrize("extra", [
    {"message": " "}, {"message": 3}, {"message": "x" * 10_001}, {"file": "a"},
    {"file": {"filename": "a", "data_base64": "###"}}, {"file": {"filename": "a", "data_base64": ""}},
    {"message": "", "has_file": True},
])  # fmt: skip
def test_ungueltiger_inhalt(welt, extra):
    with pytest.raises(outbound.OutboundError):
        outbound.outbound({"recipient": "+491701111111", "approved": ["+491701111111"], **extra})
    assert welt == []


def test_backend_fehler(welt, monkeypatch):
    auftrag = {"recipient": "+491701111111", "message": "x", "approved": ["+491701111111"]}

    def post(ergebnis):
        def f(*a, **k):
            if isinstance(ergebnis, Exception):
                raise ergebnis
            return ergebnis

        monkeypatch.setattr(outbound.requests, "post", f)

    class Fehler:
        status_code = 400

        def json(self):
            return {"error": "Unregistered user"}

    post(Fehler())
    with pytest.raises(outbound.OutboundError, match="Unregistered"):
        outbound.outbound(auftrag)
    post(outbound.requests.ConnectTimeout())
    with pytest.raises(outbound.OutboundError):
        outbound.outbound(auftrag)
    post(outbound.requests.ReadTimeout())
    with pytest.raises(outbound.OutboundUnclear):
        outbound.outbound(auftrag)


def test_token_und_proxy(monkeypatch):
    ok = {"authorization": f"Bearer {TOKEN}"}
    assert outbound.request_allowed(ok, TOKEN)
    assert not outbound.request_allowed({}, TOKEN)
    assert not outbound.request_allowed({"authorization": "Bearer "}, "")
    for kopf in ("x-forwarded-for", "x-forwarded-host", "x-real-ip", "forwarded"):
        assert not outbound.request_allowed({**ok, kopf: "1.2.3.4"}, TOKEN)
    monkeypatch.setenv("SIGNAL_INTERNAL_TOKEN", "kurz")
    with pytest.raises(SystemExit):
        outbound.internal_token()


@pytest.mark.parametrize("wert,da", [("true", True), ("false", False)])
def test_sendetools_schalter(tmp_path, wert, da):
    code = "import asyncio, main; print(*sorted(t.name for t in asyncio.run(main.mcp.list_tools())))"
    aus = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True,
        env={**os.environ, "SIGNAL_SEND_TOOLS": wert, "SIGNAL_DB_PATH": str(tmp_path / "s.db")},
    ).stdout.split()  # fmt: skip
    assert "list_messages" in aus
    for name in outbound.SEND_TOOLS:
        assert (name in aus) is da


@pytest.mark.parametrize("name", outbound.SEND_TOOLS)
def test_abgeschaltet_lehnt_ab(welt, monkeypatch, name):
    monkeypatch.setenv("SIGNAL_SEND_TOOLS", "false")
    with pytest.raises(main.ToolError, match="Versand"):
        asyncio.run(main.mcp.call_tool(name, {"recipient": "+491701111111", "message": "x"}))
    assert welt == []


def test_http_weg(welt, tmp_path):
    """Echter Serverstart: Route, Token, Proxy-Sperre und Fehlerantworten."""
    port = _free_port()
    proc = _spawn(
        tmp_path, port, MCP_API_KEY=KEY, SIGNAL_INTERNAL_TOKEN=TOKEN, SIGNAL_BACKEND_URL="http://127.0.0.1:9"
    )

    def ruf(daten, **kopf):
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/internal/outbound",
            json.dumps(daten).encode(),
            {"Content-Type": "application/json", **{k.replace("_", "-"): v for k, v in kopf.items()}},
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    try:
        for _ in range(100):
            try:
                ruf({})
                break
            except urllib.error.URLError:
                time.sleep(0.2)
        gut = {"Authorization": f"Bearer {TOKEN}"}
        auftrag = {"recipient": "+491701111111", "message": "x"}
        assert ruf(auftrag)[0] == 401
        assert ruf(auftrag, Authorization=f"Bearer {KEY}")[0] == 401
        assert ruf(auftrag, **gut, X_Forwarded_For="1.2.3.4")[0] == 401
        status, antwort = ruf(auftrag, **gut)
        assert status == 200 and antwort["recipients"][0]["known"] is True
        assert ruf([], **gut)[0] == 400
        assert ruf({**auftrag, "recipient": "u:oma.12"}, **gut)[0] == 422
        assert ruf({**auftrag, "approved": ["+491701111111"]}, **gut)[0] == 502  # Backend aus
    finally:
        proc.kill()
        proc.wait()
        proc.stdout.close()
