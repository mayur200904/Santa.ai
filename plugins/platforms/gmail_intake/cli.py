"""Operator CLI for the Gmail intake plugin."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .gmail_client import GmailClient
from .store import GmailIntakeStore, MailboxRecord


def register_cli(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="gmail_intake_command", required=True)

    add = sub.add_parser("add-mailbox", help="Register a Gmail mailbox token for intake")
    add.add_argument("--email", required=True)
    add.add_argument("--token-path", required=True)
    add.add_argument("--account-id")
    add.add_argument("--profile", default="default")
    add.add_argument("--label", action="append", dest="labels", default=["INBOX"])
    add.add_argument("--routing-rules", default="")
    add.add_argument("--telegram-chat-id", default="")
    add.add_argument("--no-telegram", action="store_true")
    add.add_argument("--store-path")

    status = sub.add_parser("status", help="Show configured Gmail intake mailboxes")
    status.add_argument("--store-path")
    status.add_argument("--json", action="store_true")

    renew = sub.add_parser("renew", help="Renew Gmail watches for configured mailboxes")
    renew.add_argument("--topic", required=True, help="Pub/Sub topic: projects/<project>/topics/<topic>")
    renew.add_argument("--store-path")


def gmail_intake_command(args) -> None:
    command = getattr(args, "gmail_intake_command", "")
    if command == "add-mailbox":
        store = GmailIntakeStore(getattr(args, "store_path", None))
        token_path = str(Path(args.token_path).expanduser())
        record = store.upsert_mailbox(
            MailboxRecord(
                account_id=(args.account_id or args.email).strip().lower(),
                email=args.email.strip(),
                token_path=token_path,
                profile=args.profile,
                labels=tuple(args.labels or ["INBOX"]),
                routing_rules=args.routing_rules,
                notify_telegram=not args.no_telegram,
                telegram_chat_id=args.telegram_chat_id,
            )
        )
        print(f"Registered Gmail mailbox: {record.email} ({record.account_id})")
        return

    if command == "status":
        store = GmailIntakeStore(getattr(args, "store_path", None))
        rows = [
            {
                "account_id": item.account_id,
                "email": item.email,
                "profile": item.profile,
                "labels": list(item.labels),
                "watch_history_id": item.watch_history_id,
                "watch_expiration_ms": item.watch_expiration_ms,
                "telegram_chat_id": item.telegram_chat_id,
            }
            for item in store.list_mailboxes()
        ]
        if args.json:
            print(json.dumps(rows, indent=2))
        elif not rows:
            print("No Gmail intake mailboxes configured.")
        else:
            for row in rows:
                print(
                    f"{row['email']} ({row['account_id']}) "
                    f"profile={row['profile']} "
                    f"history={row['watch_history_id'] or '-'} "
                    f"expiration_ms={row['watch_expiration_ms'] or '-'}"
                )
        return

    if command == "renew":
        store = GmailIntakeStore(getattr(args, "store_path", None))
        results = []
        for mailbox in store.list_mailboxes():
            try:
                client = GmailClient(mailbox.token_path)
                response = client.watch(args.topic, list(mailbox.labels))
                store.update_watch(
                    mailbox.account_id,
                    history_id=str(response.get("historyId") or ""),
                    expiration_ms=int(response["expiration"]) if response.get("expiration") else None,
                )
                results.append({"email": mailbox.email, "ok": True, **response})
            except Exception as exc:
                results.append({"email": mailbox.email, "ok": False, "error": str(exc)})
        print(json.dumps(results, indent=2))
        return

    raise SystemExit(f"Unknown gmail-intake command: {command}")
