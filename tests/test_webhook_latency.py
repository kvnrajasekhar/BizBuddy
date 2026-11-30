import asyncio
import hashlib
import hmac
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.services import whatsapp_conversation
from models.canonical import InboundMessage, MessageType, OutboundMessage
import webhook_service.main as webhook


@pytest.mark.asyncio
async def test_slow_whatsapp_processing_leaves_health_and_duplicate_responsive(monkeypatch):
    started, release = Event(), Event()
    inbound = InboundMessage(message_id="slow-whatsapp", tenant_id="merchant",
                             sender_phone="+919876543210", message_type=MessageType.TEXT)

    def slow_processing(message, *, media_bytes=None):
        started.set()
        assert release.wait(timeout=5)
        return None, OutboundMessage(recipient_phone=message.sender_phone, text_content="Processed")

    send = AsyncMock()
    monkeypatch.setattr(whatsapp_conversation, "process_whatsapp_message", slow_processing)
    monkeypatch.setattr(webhook, "meta_service", SimpleNamespace(
        dispatch_outbound=send, parse_webhook_payload=lambda payload: [inbound],
        parse_unregistered_inbound_messages=lambda payload, **kwargs: [],
    ))
    monkeypatch.setattr(webhook.settings, "META_APP_SECRET", "test-secret")
    body = b"{}"
    signature = hmac.new(b"test-secret", body, hashlib.sha256).hexdigest()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=webhook.app),
                                 base_url="http://webhook.test") as client:
        def post():
            return client.post("/webhook", content=body, headers={"X-Hub-Signature-256": f"sha256={signature}"})

        pending = asyncio.create_task(post())
        try:
            assert await asyncio.to_thread(started.wait, 2)
            assert (await asyncio.wait_for(client.get("/health"), 1)).status_code == 200
            assert (await asyncio.wait_for(post(), 1)).status_code == 200
            assert not pending.done()
        finally:
            release.set()
            assert (await pending).status_code == 200
    send.assert_awaited_once()
