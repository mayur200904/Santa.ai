from __future__ import annotations

import base64
import json

from plugins.platforms.gmail_intake.adapter import _decode_pubsub_message, _event_id
from plugins.platforms.gmail_intake.gmail_client import GmailMessage, message_ids_from_history
from plugins.platforms.gmail_intake.store import GmailIntakeStore, MailboxRecord


def _encoded_payload(payload: dict) -> str:
    return base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")


def test_decode_pubsub_message_extracts_gmail_notification() -> None:
    envelope = {
        "message": {
            "messageId": "pubsub-1",
            "data": _encoded_payload(
                {
                    "emailAddress": "support@example.com",
                    "historyId": "12345",
                }
            ),
        }
    }

    decoded = _decode_pubsub_message(envelope)

    assert decoded == {
        "emailAddress": "support@example.com",
        "historyId": "12345",
    }
    assert _event_id(envelope, decoded) == "pubsub-1"


def test_message_ids_from_history_deduplicates_in_order() -> None:
    ids = message_ids_from_history(
        [
            {
                "messagesAdded": [
                    {"message": {"id": "m1"}},
                    {"message": {"id": "m2"}},
                ]
            },
            {
                "messagesAdded": [
                    {"message": {"id": "m1"}},
                    {"message": {"id": "m3"}},
                ]
            },
        ]
    )

    assert ids == ["m1", "m2", "m3"]


def test_store_tracks_mailbox_pubsub_and_processed_message(tmp_path) -> None:
    store = GmailIntakeStore(tmp_path / "gmail.db")
    mailbox = store.upsert_mailbox(
        MailboxRecord(
            account_id="support@example.com",
            email="support@example.com",
            token_path="/tmp/token.json",
            profile="support",
            labels=("INBOX", "IMPORTANT"),
            routing_rules="Acknowledge quickly.",
            telegram_chat_id="123",
        )
    )

    assert mailbox.email == "support@example.com"
    assert mailbox.labels == ("INBOX", "IMPORTANT")
    assert store.get_mailbox_by_email("SUPPORT@example.com").account_id == "support@example.com"

    store.update_watch("support@example.com", history_id="10", expiration_ms=99)
    assert store.get_mailbox("support@example.com").watch_history_id == "10"

    inserted = store.record_pubsub_event(
        "event-1",
        payload={"emailAddress": "support@example.com", "historyId": "11"},
        account_id="support@example.com",
        email="support@example.com",
        history_id="11",
    )
    duplicate = store.record_pubsub_event("event-1", payload={})
    assert inserted is True
    assert duplicate is False

    assert store.has_processed_message("support@example.com", "m1") is False
    store.record_processed_message(
        "support@example.com",
        "m1",
        thread_id="t1",
        history_id="11",
        status="drafted",
        draft_id="draft-1",
    )
    assert store.has_processed_message("support@example.com", "m1") is True

    store.record_draft_action(
        draft_id="draft-1",
        account_id="support@example.com",
        message_id="m1",
        thread_id="t1",
        sender="Customer <customer@example.com>",
        subject="Need help",
        preview="Thanks for reaching out.",
    )
    drafts = store.list_draft_actions()
    assert drafts[0]["draft_id"] == "draft-1"
    assert drafts[0]["subject"] == "Need help"


def test_gmail_message_sender_email_parses_from_header() -> None:
    message = GmailMessage(
        id="m1",
        thread_id="t1",
        history_id="1",
        from_header="Support Lead <lead@example.com>",
        to_header="support@example.com",
        subject="Need help",
        date="Thu, 25 Jun 2026 10:00:00 +0000",
        snippet="Need help",
        labels=("INBOX",),
        body="Hello",
    )

    assert message.sender_email == "lead@example.com"
