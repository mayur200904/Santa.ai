"""Gmail API helpers for the Gmail intake platform plugin."""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import parseaddr
from html import unescape
from pathlib import Path
from typing import Any

GMAIL_AVAILABLE = False
Credentials: Any = None
Request: Any = None
build: Any = None
HttpError: Any = Exception
_google_loaded = False


GMAIL_SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.compose",
]


def load_google_modules() -> bool:
    global GMAIL_AVAILABLE, Credentials, Request, build, HttpError, _google_loaded
    if _google_loaded:
        return GMAIL_AVAILABLE
    _google_loaded = True
    try:
        from google.auth.transport.requests import Request as _Request
        from google.oauth2.credentials import Credentials as _Credentials
        from googleapiclient.discovery import build as _build
        from googleapiclient.errors import HttpError as _HttpError
    except ImportError:
        GMAIL_AVAILABLE = False
        return False
    Credentials = _Credentials
    Request = _Request
    build = _build
    HttpError = _HttpError
    GMAIL_AVAILABLE = True
    return True


def check_gmail_requirements() -> bool:
    return load_google_modules()


def _normalize_authorized_user_payload(payload: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(payload)
    normalized.setdefault("type", "authorized_user")
    return normalized


def _decode_b64url(data: str) -> bytes:
    padded = data + ("=" * (-len(data) % 4))
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _strip_html(value: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", value or "")
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</p\s*>", "\n\n", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = unescape(text)
    return re.sub(r"[ \t\r\f\v]+", " ", text).strip()


def _headers_dict(msg: dict[str, Any]) -> dict[str, str]:
    return {
        str(h.get("name", "")).lower(): str(h.get("value", ""))
        for h in msg.get("payload", {}).get("headers", [])
        if h.get("name")
    }


def _extract_body_from_payload(payload: dict[str, Any]) -> str:
    if payload.get("body", {}).get("data"):
        return _decode_b64url(payload["body"]["data"]).decode("utf-8", errors="replace")

    plain_parts: list[str] = []
    html_parts: list[str] = []
    stack = list(payload.get("parts") or [])
    while stack:
        part = stack.pop(0)
        stack.extend(part.get("parts") or [])
        data = part.get("body", {}).get("data")
        if not data:
            continue
        decoded = _decode_b64url(data).decode("utf-8", errors="replace")
        mime_type = part.get("mimeType")
        if mime_type == "text/plain":
            plain_parts.append(decoded)
        elif mime_type == "text/html":
            html_parts.append(_strip_html(decoded))
    if plain_parts:
        return "\n\n".join(p.strip() for p in plain_parts if p.strip())
    return "\n\n".join(p.strip() for p in html_parts if p.strip())


@dataclass(frozen=True)
class GmailMessage:
    id: str
    thread_id: str
    history_id: str
    from_header: str
    to_header: str
    subject: str
    date: str
    snippet: str
    labels: tuple[str, ...]
    body: str
    message_id_header: str = ""
    references_header: str = ""

    @property
    def sender_email(self) -> str:
        return parseaddr(self.from_header)[1] or self.from_header


class GmailClient:
    """Thin synchronous Gmail client for one connected mailbox."""

    def __init__(self, token_path: str | Path):
        if not load_google_modules():
            raise RuntimeError(
                "Gmail intake requires google-api-python-client and google-auth"
            )
        self.token_path = Path(token_path)
        self.creds = self._load_credentials()
        self.service = build("gmail", "v1", credentials=self.creds, cache_discovery=False)

    def _load_credentials(self):
        if not self.token_path.exists():
            raise FileNotFoundError(f"Gmail token file not found: {self.token_path}")
        creds = Credentials.from_authorized_user_file(str(self.token_path), GMAIL_SCOPES)
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            self.token_path.write_text(
                json.dumps(
                    _normalize_authorized_user_payload(json.loads(creds.to_json())),
                    indent=2,
                ),
                encoding="utf-8",
            )
        if not creds.valid:
            raise RuntimeError(f"Gmail token is invalid: {self.token_path}")
        return creds

    def watch(self, topic_name: str, label_ids: list[str]) -> dict[str, Any]:
        body: dict[str, Any] = {
            "topicName": topic_name,
            "labelFilterBehavior": "INCLUDE",
        }
        if label_ids:
            body["labelIds"] = label_ids
        return self.service.users().watch(userId="me", body=body).execute()

    def history_list(self, start_history_id: str) -> list[dict[str, Any]]:
        request = self.service.users().history().list(
            userId="me",
            startHistoryId=str(start_history_id),
            historyTypes=["messageAdded"],
        )
        items: list[dict[str, Any]] = []
        while request is not None:
            response = request.execute()
            items.extend(response.get("history", []) or [])
            request = self.service.users().history().list_next(request, response)
        return items

    def get_message(self, message_id: str) -> GmailMessage:
        msg = self.service.users().messages().get(
            userId="me",
            id=message_id,
            format="full",
        ).execute()
        headers = _headers_dict(msg)
        return GmailMessage(
            id=msg["id"],
            thread_id=msg.get("threadId", ""),
            history_id=str(msg.get("historyId", "")),
            from_header=headers.get("from", ""),
            to_header=headers.get("to", ""),
            subject=headers.get("subject", ""),
            date=headers.get("date", ""),
            snippet=msg.get("snippet", ""),
            labels=tuple(msg.get("labelIds", []) or []),
            body=_extract_body_from_payload(msg.get("payload", {}) or {}),
            message_id_header=headers.get("message-id", ""),
            references_header=headers.get("references", ""),
        )

    def ensure_label(self, name: str) -> str:
        labels = self.service.users().labels().list(userId="me").execute().get("labels", [])
        for label in labels:
            if label.get("name") == name:
                return label["id"]
        created = self.service.users().labels().create(
            userId="me",
            body={
                "name": name,
                "labelListVisibility": "labelShow",
                "messageListVisibility": "show",
            },
        ).execute()
        return created["id"]

    def add_labels(self, message_id: str, label_names: list[str]) -> None:
        if not label_names:
            return
        label_ids = [self.ensure_label(name) for name in label_names]
        self.service.users().messages().modify(
            userId="me",
            id=message_id,
            body={"addLabelIds": label_ids},
        ).execute()

    def create_reply_draft(self, original: GmailMessage, body_text: str) -> dict[str, Any]:
        reply = EmailMessage()
        reply["To"] = original.from_header
        reply["Subject"] = original.subject if original.subject.lower().startswith("re:") else f"Re: {original.subject}"
        if original.message_id_header:
            reply["In-Reply-To"] = original.message_id_header
            references = original.references_header
            reply["References"] = f"{references} {original.message_id_header}".strip()
        reply.set_content(body_text)

        raw = base64.urlsafe_b64encode(reply.as_bytes()).decode("ascii")
        return self.service.users().drafts().create(
            userId="me",
            body={
                "message": {
                    "raw": raw,
                    "threadId": original.thread_id,
                }
            },
        ).execute()


def message_ids_from_history(history_items: list[dict[str, Any]]) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    for item in history_items:
        for added in item.get("messagesAdded", []) or []:
            msg = added.get("message", {}) or {}
            message_id = msg.get("id")
            if message_id and message_id not in seen:
                seen.add(message_id)
                ids.append(message_id)
    return ids
