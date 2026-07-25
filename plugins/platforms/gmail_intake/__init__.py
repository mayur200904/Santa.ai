"""Gmail Pub/Sub push intake platform plugin."""

from __future__ import annotations

from .adapter import GmailIntakeAdapter, check_requirements, register_platform
from .cli import gmail_intake_command, register_cli


def register(ctx) -> None:
    register_platform(ctx)
    ctx.register_cli_command(
        name="gmail-intake",
        help="Inspect and operate Gmail Pub/Sub intake",
        setup_fn=register_cli,
        handler_fn=gmail_intake_command,
        description=(
            "Operator CLI for Gmail Pub/Sub push intake. Registers mailboxes, "
            "shows watch state, and renews Gmail watches."
        ),
    )


__all__ = ["GmailIntakeAdapter", "check_requirements", "register"]
