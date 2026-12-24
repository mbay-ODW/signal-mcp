"""Internal send access for a separate sending service.

The service decides *whether* a message may go out, this module resolves *who*
would receive it and sends only when that address was approved:

* ``POST /internal/outbound`` with ``approved: []`` returns ``not_approved`` and the
  resolved recipient with ``known`` (no side effect),
* the same request with the address in ``approved`` sends.

It needs its own token (``SIGNAL_INTERNAL_TOKEN``) and refuses anything that came
through a reverse proxy. With ``SIGNAL_SEND_TOOLS=false`` the MCP tools that send
disappear, so nothing leaves past the sending service.
"""

import base64
import binascii
import hmac
import mimetypes
import os
import re
import sqlite3
from contextlib import closing
from typing import Any

import requests

import db
import signal_backend

SEND_TOOLS = ("send_message", "send_reaction")
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_TEXT = 10_000
MIN_TOKEN = 32

_UUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_PROXY_HEADERS = ("x-forwarded-for", "x-forwarded-host", "x-real-ip", "forwarded")


class OutboundError(Exception):
    """Nothing was sent."""


class OutboundUnclear(Exception):
    """The connection broke while sending."""


def send_tools_enabled() -> bool:
    return os.getenv("SIGNAL_SEND_TOOLS", "true").strip().lower() not in ("0", "false", "no", "off")


def internal_token() -> str:
    token = os.getenv("SIGNAL_INTERNAL_TOKEN", "").strip()
    if token and len(token) < MIN_TOKEN:
        raise SystemExit(f"[outbound] SIGNAL_INTERNAL_TOKEN needs at least {MIN_TOKEN} characters")
    return token


def request_allowed(headers: Any, token: str) -> bool:
    if not token or any(headers.get(h) for h in _PROXY_HEADERS):
        return False
    return hmac.compare_digest(headers.get("authorization", "").encode(), f"Bearer {token}".encode())


# ----------------------------------------------------------------------
# Recipient
# ----------------------------------------------------------------------
def _b64(value: str) -> bytes | None:
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return None


def _resolve_group(jid: str) -> dict[str, Any]:
    """The history stores ``group.<internal id>``, the backend sends to
    ``group.<base64 of the internal id>``; both forms are accepted."""
    internal = jid.removeprefix("group.")
    raw = _b64(internal)
    if raw is not None and len(raw) not in (16, 32):
        internal = raw.decode("ascii", "replace")
        raw = _b64(internal)
    if raw is None or len(raw) not in (16, 32):  # group v1 / v2
        raise OutboundError("Unknown group id")
    backend_id = "group." + base64.b64encode(internal.encode()).decode()
    return {"to": backend_id, "address": f"group.{internal}", "chats": [f"group.{internal}"], "group": True}


def resolve(recipient: str) -> dict[str, Any]:
    """Return backend recipient, display address and all chat jids of the same recipient."""
    r = (recipient or "").strip()
    if r.startswith("group."):
        return _resolve_group(r)
    if _UUID.fullmatch(r.lower()):
        number, uuid = None, r.lower()
    else:
        number, uuid = re.sub(r"[\s()/.\-]", "", r), None
        if number.startswith("00"):
            number = f"+{number[2:]}"
        # Also keeps out usernames: they say nothing about who is behind them.
        if not re.fullmatch(r"\+[1-9][0-9]{6,14}", number):
            raise OutboundError("Recipient must be a phone number like +491701234567 or a chat jid")
    for c in signal_backend.list_contacts():  # a chat may run under the number or the uuid
        if (number and c.get("number") == number) or (uuid and c.get("uuid") == uuid):
            number, uuid = number or c.get("number") or None, uuid or c.get("uuid") or None
            break
    address = number or uuid
    return {"to": address, "address": address, "chats": [x for x in (number, uuid) if x], "group": False}


def _query(sql: str, chats: list[str]) -> Any:
    marks = ",".join("?" * len(chats))
    with closing(sqlite3.connect(f"file:{db.DB_PATH}?mode=ro", uri=True, timeout=5.0)) as conn:
        row = conn.execute(sql.format(marks=marks), chats).fetchone()
    return row[0] if row else None


def written_before(chats: list[str]) -> bool:
    return bool(_query("SELECT 1 FROM messages WHERE is_from_me = 1 AND chat_jid IN ({marks}) LIMIT 1", chats))


def _name(target: dict[str, Any]) -> str | None:
    name = _query("SELECT name FROM chats WHERE jid IN ({marks}) AND name != '' LIMIT 1", target["chats"])
    if not name and target["group"]:
        name = next((g.get("name") for g in signal_backend.list_groups() if g.get("id") == target["to"]), None)
    return name or None


# ----------------------------------------------------------------------
# Sending
# ----------------------------------------------------------------------
def _attachment(file: Any) -> str | None:
    """Check the file and return it in the backend's data-URI form."""
    if file is None:
        return None
    if not isinstance(file, dict):
        raise OutboundError("file must be an object")
    name = os.path.basename(str(file.get("filename") or "").replace("\\", "/"))
    name = re.sub(r"[\x00-\x1f;,]", "", name).strip().lstrip(".")[-150:] or "file"
    data = _b64(str(file.get("data_base64") or ""))
    if data is None:
        raise OutboundError("file.data_base64 is not valid base64")
    if not data or len(data) > MAX_FILE_BYTES:
        raise OutboundError(f"file must have 1 to {MAX_FILE_BYTES} bytes")
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    return f"data:{mime};filename={name};base64,{base64.b64encode(data).decode()}"


def _send(to: str, message: str, attachment: str | None) -> None:
    payload: dict[str, Any] = {"number": signal_backend.SIGNAL_NUMBER, "recipients": [to], "message": message}
    if attachment:
        payload["base64_attachments"] = [attachment]
    try:
        resp = requests.post(f"{signal_backend.BACKEND_URL}/v2/send", json=payload, timeout=(5, 120))
    except requests.ConnectTimeout as e:
        raise OutboundError("Signal backend not reachable") from e
    except requests.RequestException as e:
        raise OutboundUnclear("Connection to the Signal backend broke while sending") from e
    if resp.status_code not in (200, 201):
        try:
            reason = str(resp.json().get("error"))[:300]
        except (ValueError, AttributeError):
            reason = f"HTTP {resp.status_code}"
        raise OutboundError(f"Signal backend: {reason}")


def outbound(body: dict[str, Any]) -> dict[str, Any]:
    target = resolve(str(body.get("recipient") or ""))
    message = body.get("message") or ""
    if not isinstance(message, str) or len(message) > MAX_TEXT:
        raise OutboundError(f"message must be text with at most {MAX_TEXT} characters")
    attachment = _attachment(body.get("file"))
    if not message.strip() and attachment is None and not body.get("has_file"):
        raise OutboundError("message or file is required")
    approved = body.get("approved")
    if not isinstance(approved, list) or target["address"] not in approved:
        return {
            "status": "not_approved",
            "recipients": [
                {
                    "address": target["address"],
                    "name": _name(target),
                    "group": target["group"],
                    "known": written_before(target["chats"]),
                }
            ],
        }
    if not message.strip() and attachment is None:
        raise OutboundError("message or file is required")
    _send(target["to"], message, attachment)
    return {"status": "sent", "address": target["address"]}
