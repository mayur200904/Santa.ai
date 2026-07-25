"""Gmail Pub/Sub push intake platform adapter."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import socket
from typing import Any

try:
    from aiohttp import web

    AIOHTTP_AVAILABLE = True
except ImportError:
    web = None  # type: ignore[assignment]
    AIOHTTP_AVAILABLE = False

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, MessageEvent, MessageType, SendResult

from .gmail_client import (
    GmailClient,
    GmailMessage,
    HttpError,
    check_gmail_requirements,
    message_ids_from_history,
)
from .store import GmailIntakeStore, MailboxRecord


Platform("gmail_intake")

logger = logging.getLogger("gateway.platforms.gmail_intake")

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8655
DEFAULT_PATH = "/gmail-intake/pubsub"
DEFAULT_TOPIC_ENV = "GMAIL_INTAKE_PUBSUB_TOPIC"
_SKIP_LABELS = {"SENT", "DRAFT", "SPAM", "TRASH", "CATEGORY_PROMOTIONS"}


def check_requirements() -> bool:
    return AIOHTTP_AVAILABLE and check_gmail_requirements()


def _env_enablement() -> dict[str, Any] | None:
    topic = os.getenv(DEFAULT_TOPIC_ENV, "").strip()
    if not topic:
        return None
    return {
        "pubsub_topic": topic,
        "public_url": os.getenv("GMAIL_INTAKE_PUBLIC_URL", "").strip(),
        "host": os.getenv("GMAIL_INTAKE_HOST", DEFAULT_HOST).strip() or DEFAULT_HOST,
        "port": int(os.getenv("GMAIL_INTAKE_PORT", str(DEFAULT_PORT))),
        "webhook_path": os.getenv("GMAIL_INTAKE_WEBHOOK_PATH", DEFAULT_PATH).strip() or DEFAULT_PATH,
    }


def _validate_config(config: PlatformConfig) -> bool:
    extra = config.extra or {}
    if not extra.get("pubsub_topic") and not os.getenv(DEFAULT_TOPIC_ENV, "").strip():
        return False
    return True


def _is_connected(config: PlatformConfig) -> bool:
    return _validate_config(config)


def _decode_pubsub_message(payload: dict[str, Any]) -> dict[str, Any]:
    message = payload.get("message")
    if not isinstance(message, dict):
        raise ValueError("missing Pub/Sub message envelope")
    data = message.get("data")
    if not isinstance(data, str) or not data:
        raise ValueError("missing Pub/Sub message data")
    padded = data + ("=" * (-len(data) % 4))
    decoded = base64.b64decode(padded).decode("utf-8")
    inner = json.loads(decoded)
    if not isinstance(inner, dict):
        raise ValueError("Pub/Sub data is not a JSON object")
    return inner


def _event_id(payload: dict[str, Any], notification: dict[str, Any]) -> str:
    message = payload.get("message") or {}
    explicit = message.get("messageId") or message.get("message_id")
    if explicit:
        return str(explicit)
    canonical = json.dumps(notification, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _mailbox_from_config(item: dict[str, Any]) -> MailboxRecord:
    email = str(item.get("email") or "").strip()
    account_id = str(item.get("account_id") or email).strip().lower()
    token_path = str(item.get("token_path") or "").strip()
    if not email or not account_id or not token_path:
        raise ValueError("gmail_intake mailboxes require email/account_id/token_path")
    labels_raw = item.get("labels") or ["INBOX"]
    labels = tuple(str(label).strip() for label in labels_raw if str(label).strip())
    return MailboxRecord(
        account_id=account_id,
        email=email,
        token_path=token_path,
        profile=str(item.get("profile") or "default").strip() or "default",
        labels=labels or ("INBOX",),
        routing_rules=str(item.get("routing_rules") or "").strip(),
        notify_telegram=bool(item.get("notify_telegram", True)),
        telegram_chat_id=str(item.get("telegram_chat_id") or "").strip(),
    )


class GmailIntakeAdapter(BasePlatformAdapter):
    """Receives Gmail Pub/Sub push notifications and creates Gmail drafts."""

    def __init__(self, config: PlatformConfig):
        super().__init__(config, Platform("gmail_intake"))
        extra = config.extra or {}
        self._host = str(extra.get("host") or DEFAULT_HOST)
        self._port = int(extra.get("port") or DEFAULT_PORT)
        self._path = str(extra.get("webhook_path") or DEFAULT_PATH)
        if not self._path.startswith("/"):
            self._path = f"/{self._path}"
        self._pubsub_topic = str(extra.get("pubsub_topic") or os.getenv(DEFAULT_TOPIC_ENV, "")).strip()
        self._public_url = str(extra.get("public_url") or os.getenv("GMAIL_INTAKE_PUBLIC_URL", "")).strip()
        self._oidc_audience = str(extra.get("oidc_audience") or self._public_url).strip()
        self._store = GmailIntakeStore(extra.get("store_path"))
        self._runner = None
        self._queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()
        self._worker_task: asyncio.Task | None = None
        self._watch_task: asyncio.Task | None = None
        self._clients: dict[str, GmailClient] = {}
        self._draft_contexts: dict[str, tuple[MailboxRecord, GmailMessage]] = {}
        self.gateway_runner = None

        for item in extra.get("mailboxes") or []:
            if isinstance(item, dict):
                self._store.upsert_mailbox(_mailbox_from_config(item))

    async def connect(self) -> bool:
        if not AIOHTTP_AVAILABLE:
            logger.warning("[gmail_intake] aiohttp is not installed")
            return False
        if not self._pubsub_topic:
            logger.warning("[gmail_intake] pubsub_topic is required")
            return False

        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.settimeout(1)
                sock.connect(("127.0.0.1", self._port))
            logger.error("[gmail_intake] Port %d is already in use", self._port)
            return False
        except (ConnectionRefusedError, OSError):
            pass

        app = web.Application(client_max_size=256 * 1024)
        app.router.add_get("/health", self._handle_health)
        app.router.add_post(self._path, self._handle_pubsub_push)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        await web.TCPSite(self._runner, self._host, self._port).start()
        self._worker_task = asyncio.create_task(self._worker_loop())
        self._watch_task = asyncio.create_task(self._renew_watches_loop())
        self._mark_connected()
        logger.info("[gmail_intake] Listening on %s:%d%s", self._host, self._port, self._path)
        return True

    async def disconnect(self) -> None:
        for task in (self._worker_task, self._watch_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
        self._mark_disconnected()

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        pending = self._draft_contexts.pop(str(chat_id), None)
        if pending is None:
            logger.info("[gmail_intake] Agent response for %s: %s", chat_id, content[:300])
            return SendResult(success=True)

        mailbox, message = pending
        try:
            client = self._client_for(mailbox)
            draft = await asyncio.to_thread(client.create_reply_draft, message, content)
            draft_id = str(draft.get("id") or "")
            await asyncio.to_thread(
                client.add_labels,
                message.id,
                ["Hermes/Drafted"],
            )
            self._store.record_processed_message(
                mailbox.account_id,
                message.id,
                thread_id=message.thread_id,
                history_id=message.history_id,
                status="drafted",
                draft_id=draft_id,
            )
            self._store.record_draft_action(
                draft_id=draft_id,
                account_id=mailbox.account_id,
                message_id=message.id,
                thread_id=message.thread_id,
                sender=message.from_header,
                subject=message.subject,
                preview=content,
            )
            await self._notify_review(mailbox, message, draft_id, content)
            return SendResult(success=True, message_id=draft_id)
        except Exception as exc:
            logger.exception("[gmail_intake] Failed creating draft for %s", message.id)
            self._store.record_processed_message(
                mailbox.account_id,
                message.id,
                thread_id=message.thread_id,
                history_id=message.history_id,
                status="needs_review",
                error=str(exc),
            )
            return SendResult(success=False, error=str(exc))

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        return {"name": str(chat_id), "type": "email"}

    async def renew_watches(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for mailbox in self._store.list_mailboxes():
            try:
                client = self._client_for(mailbox)
                response = await asyncio.to_thread(
                    client.watch,
                    self._pubsub_topic,
                    list(mailbox.labels),
                )
                self._store.update_watch(
                    mailbox.account_id,
                    history_id=str(response.get("historyId") or ""),
                    expiration_ms=int(response["expiration"]) if response.get("expiration") else None,
                )
                results.append({"account_id": mailbox.account_id, "ok": True, **response})
            except Exception as exc:
                logger.warning("[gmail_intake] Watch renewal failed for %s: %s", mailbox.email, exc)
                results.append({"account_id": mailbox.account_id, "ok": False, "error": str(exc)})
        return results

    async def _handle_health(self, request) -> Any:
        return web.json_response(
            {
                "ok": True,
                "platform": "gmail_intake",
                "mailboxes": len(self._store.list_mailboxes()),
            }
        )

    async def _handle_pubsub_push(self, request) -> Any:
        if self._oidc_audience:
            verified = await self._verify_oidc(request)
            if not verified:
                return web.json_response({"error": "unauthorized"}, status=401)

        try:
            payload = await request.json()
            notification = _decode_pubsub_message(payload)
            event_id = _event_id(payload, notification)
            email = str(notification.get("emailAddress") or "")
            history_id = str(notification.get("historyId") or "")
            mailbox = self._store.get_mailbox_by_email(email)
            inserted = self._store.record_pubsub_event(
                event_id,
                payload=notification,
                account_id=mailbox.account_id if mailbox else "",
                email=email,
                history_id=history_id,
            )
            if inserted:
                await self._queue.put((event_id, notification))
            return web.json_response({"status": "accepted", "event_id": event_id}, status=202)
        except Exception as exc:
            logger.warning("[gmail_intake] Invalid Pub/Sub push: %s", exc)
            return web.json_response({"error": str(exc)}, status=400)

    async def _verify_oidc(self, request) -> bool:
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return False
        token = auth.removeprefix("Bearer ").strip()
        try:
            from google.auth.transport.requests import Request as GoogleRequest
            from google.oauth2 import id_token

            await asyncio.to_thread(id_token.verify_oauth2_token, token, GoogleRequest(), self._oidc_audience)
            return True
        except Exception:
            logger.debug("[gmail_intake] Pub/Sub OIDC verification failed", exc_info=True)
            return False

    async def _worker_loop(self) -> None:
        while True:
            event_id, notification = await self._queue.get()
            try:
                await self._process_notification(event_id, notification)
                self._store.mark_pubsub_event(event_id, "processed")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("[gmail_intake] Notification processing failed")
                self._store.mark_pubsub_event(event_id, "failed", str(exc))
            finally:
                self._queue.task_done()

    async def _renew_watches_loop(self) -> None:
        await self.renew_watches()
        while True:
            await asyncio.sleep(12 * 60 * 60)
            await self.renew_watches()

    async def _process_notification(self, event_id: str, notification: dict[str, Any]) -> None:
        email = str(notification.get("emailAddress") or "")
        mailbox = self._store.get_mailbox_by_email(email)
        if mailbox is None:
            logger.warning("[gmail_intake] No mailbox configured for %s", email)
            return
        if not mailbox.watch_history_id:
            logger.warning("[gmail_intake] Mailbox %s has no baseline history id", mailbox.email)
            return

        client = self._client_for(mailbox)
        try:
            history_items = await asyncio.to_thread(client.history_list, mailbox.watch_history_id)
        except HttpError as exc:
            if getattr(getattr(exc, "resp", None), "status", None) == 404:
                self._store.update_watch(
                    mailbox.account_id,
                    history_id=str(notification.get("historyId") or ""),
                    expiration_ms=mailbox.watch_expiration_ms,
                )
                logger.warning("[gmail_intake] Stale history for %s; re-baselined", mailbox.email)
                return
            raise

        latest_history_id = str(notification.get("historyId") or mailbox.watch_history_id)
        for message_id in message_ids_from_history(history_items):
            if self._store.has_processed_message(mailbox.account_id, message_id):
                continue
            message = await asyncio.to_thread(client.get_message, message_id)
            latest_history_id = max(latest_history_id, message.history_id, key=lambda value: int(value or "0"))
            if self._should_skip(message):
                self._store.record_processed_message(
                    mailbox.account_id,
                    message.id,
                    thread_id=message.thread_id,
                    history_id=message.history_id,
                    status="skipped",
                )
                continue
            await self._dispatch_email(mailbox, message)

        self._store.update_watch(
            mailbox.account_id,
            history_id=latest_history_id,
            expiration_ms=mailbox.watch_expiration_ms,
        )

    def _should_skip(self, message: GmailMessage) -> bool:
        labels = set(message.labels)
        if labels & _SKIP_LABELS:
            return True
        sender = message.sender_email.lower()
        return sender == "" or sender == "mailer-daemon" or "no-reply" in sender or "noreply" in sender

    async def _dispatch_email(self, mailbox: MailboxRecord, message: GmailMessage) -> None:
        chat_id = f"gmail:{mailbox.account_id}:{message.thread_id or message.id}"
        self._draft_contexts[chat_id] = (mailbox, message)
        prompt = self._build_prompt(mailbox, message)
        source = self.build_source(
            chat_id=chat_id,
            chat_name=f"Gmail {mailbox.email}",
            chat_type="email",
            user_id=message.sender_email,
            user_name=message.from_header,
            thread_id=message.thread_id,
        )
        source.profile = mailbox.profile
        event = MessageEvent(
            text=prompt,
            message_type=MessageType.TEXT,
            source=source,
            raw_message={
                "account_id": mailbox.account_id,
                "message_id": message.id,
                "thread_id": message.thread_id,
                "subject": message.subject,
            },
            message_id=message.id,
            internal=True,
        )
        await self.handle_message(event)

    def _build_prompt(self, mailbox: MailboxRecord, message: GmailMessage) -> str:
        rules = f"\nMailbox routing rules:\n{mailbox.routing_rules}\n" if mailbox.routing_rules else ""
        return (
            "You are Hermes drafting an email acknowledgement for a human review workflow.\n"
            "Create a concise, professional reply draft only. Do not claim the email was sent. "
            "If the request needs a human decision, write a safe acknowledgement and mention the team will follow up.\n"
            f"{rules}\n"
            f"Mailbox: {mailbox.email}\n"
            f"From: {message.from_header}\n"
            f"To: {message.to_header}\n"
            f"Subject: {message.subject}\n"
            f"Date: {message.date}\n\n"
            f"Email body:\n{message.body[:20000]}"
        )

    async def _notify_review(
        self,
        mailbox: MailboxRecord,
        message: GmailMessage,
        draft_id: str,
        draft_body: str,
    ) -> None:
        notice = (
            "Gmail draft ready for review\n"
            f"Mailbox: {mailbox.email}\n"
            f"From: {message.from_header}\n"
            f"Subject: {message.subject}\n"
            f"Draft ID: {draft_id}\n\n"
            f"{draft_body[:1200]}"
        )
        logger.info("[gmail_intake] %s", notice.replace("\n", " | ")[:1000])
        if not mailbox.notify_telegram or not mailbox.telegram_chat_id or not self.gateway_runner:
            return
        adapter = getattr(self.gateway_runner, "adapters", {}).get(Platform.TELEGRAM)
        if adapter:
            await adapter.send(mailbox.telegram_chat_id, notice)

    def _client_for(self, mailbox: MailboxRecord) -> GmailClient:
        client = self._clients.get(mailbox.account_id)
        if client is None:
            client = GmailClient(mailbox.token_path)
            self._clients[mailbox.account_id] = client
        return client


def register_platform(ctx) -> None:
    ctx.register_platform(
        name="gmail_intake",
        label="Gmail Intake",
        adapter_factory=lambda cfg: GmailIntakeAdapter(cfg),
        check_fn=check_requirements,
        validate_config=_validate_config,
        is_connected=_is_connected,
        required_env=[DEFAULT_TOPIC_ENV],
        install_hint="pip install google-api-python-client google-auth aiohttp",
        env_enablement_fn=_env_enablement,
        emoji="📬",
        allow_update_command=False,
        platform_hint=(
            "You are drafting Gmail acknowledgements for human review. "
            "Never say an email was sent; the Gmail intake adapter creates drafts only."
        ),
    )
