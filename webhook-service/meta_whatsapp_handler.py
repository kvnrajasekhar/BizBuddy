"""
Meta WhatsApp Business Cloud API Client & Webhook Ingestion Handler.
Handles Webhook verification, payload normalization into InboundMessage,
media downloading (voice notes & kacha bills), and outbound message dispatching.
"""

import logging
import re
from typing import Any, Dict, List, Optional
import httpx

from config import settings
from models.canonical import CanonicalButton, CanonicalListRow, CanonicalListSection, ChannelType, InboundMessage, MessageType, OutboundMessage
from models.whatsapp_meta import (
    MetaInteractiveAction,
    MetaInteractiveBody,
    MetaInteractiveButton,
    MetaInteractiveButtonReply,
    MetaInteractiveFooter,
    MetaInteractiveHeader,
    MetaInteractivePayload,
    MetaInteractiveRow,
    MetaInteractiveSection,
    MetaMediaPayload,
    MetaMessage,
    MetaMessageType,
    MetaSendMessageRequest,
    MetaSendResponse,
    MetaTextPayload,
    MetaWebhookPayload,
)

logger = logging.getLogger("meta-whatsapp-handler")
_LEGACY_BRAND = re.compile(r"\bClandexis (?:Invisible\s+)?ERP\b", re.IGNORECASE)


def _customer_brand(text: Optional[str]) -> Optional[str]:
    return _LEGACY_BRAND.sub("Clandexis", text) if text else text

def resolve_sender(sender_phone: str) -> Optional[str]:
    from app.services.whatsapp_identity import resolve_phone
    return resolve_phone(sender_phone)


class MetaWhatsAppService:
    def __init__(
        self,
        token: Optional[str] = None,
        phone_number_id: Optional[str] = None,
        app_secret: Optional[str] = None,
    ):
        self.token = token or settings.META_WHATSAPP_TOKEN or ""
        self.phone_number_id = phone_number_id or settings.META_PHONE_NUMBER_ID or ""
        self.app_secret = app_secret or settings.META_APP_SECRET or ""
        self.api_version = settings.META_API_VERSION
        self.graph_base_url = settings.META_GRAPH_BASE_URL
        self.http_client = httpx.AsyncClient(timeout=30.0)

        # Collect and recognize all allowed phone number IDs
        self.allowed_phone_number_ids = set()
        if self.phone_number_id:
            for pid in str(self.phone_number_id).replace(",", " ").split():
                if pid.strip():
                    self.allowed_phone_number_ids.add(pid.strip())

        # Recognized project phone IDs (business account & test sandbox account)
        KNOWN_PROJECT_PHONE_IDS = {"1461651120366905", "1378627142011047"}
        # If configured with project IDs or defaults, allow both so neither is dropped
        if not self.phone_number_id or any(pid in KNOWN_PROJECT_PHONE_IDS for pid in self.allowed_phone_number_ids):
            self.allowed_phone_number_ids.update(KNOWN_PROJECT_PHONE_IDS)

    async def close(self):
        await self.http_client.aclose()

    # ==========================================================================
    # Webhook Parsing & Normalization
    # ==========================================================================

    def parse_webhook_payload(self, raw_data: Dict[str, Any]) -> List[InboundMessage]:
        """
        Parses raw webhook JSON payload into a list of normalized canonical InboundMessages.
        """
        inbound_messages: List[InboundMessage] = []
        try:
            payload = MetaWebhookPayload.model_validate(raw_data)
        except Exception as e:
            logger.error("Invalid Meta webhook schema")
            return inbound_messages

        for entry in payload.entry:
            for change in entry.changes:
                value = change.value
                if not value.messages:
                    # Ignore status delivery receipts or empty message batches
                    continue
                incoming_pid = value.metadata.phone_number_id
                if self.allowed_phone_number_ids and incoming_pid and incoming_pid not in self.allowed_phone_number_ids:
                    logger.warning("Dropped message for mismatched phone_number_id: %s not in %s", incoming_pid, self.allowed_phone_number_ids)
                    continue

                contact_map = {c.wa_id: (c.profile.name if c.profile else None) for c in value.contacts or []}

                for msg in value.messages:
                    if self._is_onboarding_action(msg):
                        continue
                    sender_wa_id = msg.from_user
                    from app.services.whatsapp_identity import normalize_phone
                    try:
                        sender_phone = normalize_phone(sender_wa_id)
                    except ValueError:
                        continue
                    if sender_phone == normalize_phone(value.metadata.display_phone_number):
                        continue
                    sender_name = contact_map.get(sender_wa_id)
                    if not re.fullmatch(r"\+[1-9][0-9]{1,14}", sender_phone):
                        continue
                    tenant_id = resolve_sender(sender_phone)
                    if not tenant_id:
                        continue

                    canonical_msg = self._normalize_message(
                        msg=msg,
                        tenant_id=tenant_id,
                        sender_phone=sender_phone,
                        sender_name=sender_name,
                        recipient_phone_id=incoming_pid,
                        raw_payload={"object": raw_data.get("object"), "entry": [{
                            "id": entry.id, "changes": [{"field": change.field, "value": {
                                "metadata": value.metadata.model_dump(mode="json"),
                                "messages": [msg.model_dump(mode="json", by_alias=True, exclude_none=True)]
                            }}]
                        }]},
                    )
                    if canonical_msg:
                        inbound_messages.append(canonical_msg)

        return inbound_messages

    def extract_unregistered_senders(self, raw_data: Dict[str, Any]) -> List[str]:
        """
        Extracts sender phone numbers that are not linked to an active merchant account.
        """
        unregistered: List[str] = []
        try:
            payload = MetaWebhookPayload.model_validate(raw_data)
        except Exception:
            return unregistered

        for entry in payload.entry:
            for change in entry.changes:
                value = change.value
                if not value.messages:
                    continue
                incoming_pid = value.metadata.phone_number_id
                if self.allowed_phone_number_ids and incoming_pid and incoming_pid not in self.allowed_phone_number_ids:
                    continue

                for msg in value.messages:
                    sender_wa_id = msg.from_user
                    from app.services.whatsapp_identity import normalize_phone
                    try:
                        sender_phone = normalize_phone(sender_wa_id)
                    except ValueError:
                        continue
                    if sender_phone == normalize_phone(value.metadata.display_phone_number):
                        continue
                    if not re.fullmatch(r"\+[1-9][0-9]{1,14}", sender_phone):
                        continue
                    tenant_id = resolve_sender(sender_phone)
                    if not tenant_id and sender_phone not in unregistered:
                        unregistered.append(sender_phone)

        return unregistered

    def parse_unregistered_inbound_messages(
        self,
        raw_data: Dict[str, Any],
        *,
        include_registered_onboarding_actions: bool = False,
    ) -> List[InboundMessage]:
        """
        Parses onboarding messages from unregistered senders, plus optional stale onboarding
        actions from registered senders so they cannot reach transaction processing.
        """
        inbound_messages: List[InboundMessage] = []
        try:
            payload = MetaWebhookPayload.model_validate(raw_data)
        except Exception:
            return inbound_messages

        for entry in payload.entry:
            for change in entry.changes:
                value = change.value
                if not value.messages:
                    continue
                incoming_pid = value.metadata.phone_number_id
                if self.allowed_phone_number_ids and incoming_pid and incoming_pid not in self.allowed_phone_number_ids:
                    continue

                contact_map = {c.wa_id: (c.profile.name if c.profile else None) for c in value.contacts or []}

                for msg in value.messages:
                    sender_wa_id = msg.from_user
                    from app.services.whatsapp_identity import normalize_phone
                    try:
                        sender_phone = normalize_phone(sender_wa_id)
                    except ValueError:
                        continue
                    if sender_phone == normalize_phone(value.metadata.display_phone_number):
                        continue
                    if not re.fullmatch(r"\+[1-9][0-9]{1,14}", sender_phone):
                        continue
                    tenant_id = resolve_sender(sender_phone)
                    onboarding_action = self._is_onboarding_action(msg)
                    if tenant_id and not (include_registered_onboarding_actions and onboarding_action):
                        continue  # Already registered

                    sender_name = contact_map.get(sender_wa_id)
                    canonical_msg = self._normalize_message(
                        msg=msg,
                        tenant_id=tenant_id or sender_phone,
                        sender_phone=sender_phone,
                        sender_name=sender_name,
                        recipient_phone_id=incoming_pid,
                        raw_payload={"object": raw_data.get("object"), "entry": [{
                            "id": entry.id, "changes": [{"field": change.field, "value": {
                                "metadata": value.metadata.model_dump(mode="json"),
                                "messages": [msg.model_dump(mode="json", by_alias=True, exclude_none=True)]
                            }}]
                        }]},
                    )
                    if canonical_msg:
                        inbound_messages.append(canonical_msg)

        return inbound_messages

    @staticmethod
    def _is_onboarding_action(msg: MetaMessage) -> bool:
        if msg.type != MetaMessageType.INTERACTIVE or not msg.interactive:
            return False
        action_id = (
            msg.interactive.button_reply.id
            if msg.interactive.button_reply
            else msg.interactive.list_reply.id if msg.interactive.list_reply else None
        )
        return MetaWhatsAppService.is_onboarding_action_id(action_id)

    @staticmethod
    def is_onboarding_action_id(action_id: Optional[str]) -> bool:
        if not action_id:
            return False
        return (
            action_id.startswith(("MSME_ONBOARD_", "LANG_"))
            or action_id in ("PIN_SKIP", "ONBOARD_START", "ONBOARD_RESET", "RESET")
        )

    def _normalize_message(
        self,
        msg: MetaMessage,
        tenant_id: str,
        sender_phone: str,
        sender_name: Optional[str],
        raw_payload: Dict[str, Any],
        recipient_phone_id: Optional[str] = None,
    ) -> Optional[InboundMessage]:
        """
        Converts single MetaMessage into normalized InboundMessage.
        """
        msg_type = MessageType.UNKNOWN
        text_content = None
        media_id = None
        media_mime_type = None
        interactive_id = None
        interactive_title = None

        if msg.type == MetaMessageType.TEXT and msg.text:
            msg_type = MessageType.TEXT
            text_content = msg.text.body

        elif msg.type in (MetaMessageType.AUDIO, MetaMessageType.VOICE) and (msg.audio or msg.voice):
            msg_type = MessageType.AUDIO
            media_obj = msg.voice or msg.audio
            media_id = media_obj.id
            media_mime_type = media_obj.mime_type

        elif msg.type == MetaMessageType.IMAGE and msg.image:
            msg_type = MessageType.IMAGE
            media_id = msg.image.id
            media_mime_type = msg.image.mime_type
            text_content = msg.image.caption

        elif msg.type == MetaMessageType.DOCUMENT and msg.document:
            msg_type = MessageType.DOCUMENT
            media_id = msg.document.id
            media_mime_type = msg.document.mime_type
            text_content = msg.document.caption

        elif msg.type == MetaMessageType.INTERACTIVE and msg.interactive:
            interactive = msg.interactive
            if interactive.button_reply:
                msg_type = MessageType.INTERACTIVE_BUTTON
                interactive_id = interactive.button_reply.id
                interactive_title = interactive.button_reply.title
                text_content = interactive.button_reply.title
            elif interactive.list_reply:
                msg_type = MessageType.INTERACTIVE_LIST
                interactive_id = interactive.list_reply.id
                interactive_title = interactive.list_reply.title
                text_content = interactive.list_reply.title

        return InboundMessage(
            message_id=msg.id,
            tenant_id=tenant_id,
            sender_phone=sender_phone,
            sender_name=sender_name,
            channel=ChannelType.META_WHATSAPP,
            message_type=msg_type,
            text_content=text_content,
            media_id=media_id,
            media_mime_type=media_mime_type,
            interactive_id=interactive_id,
            interactive_title=interactive_title,
            raw_payload=raw_payload,
            recipient_phone_id=recipient_phone_id,
        )

    # ==========================================================================
    # Media Retrieval
    # ==========================================================================

    async def get_media_url(self, media_id: str) -> Optional[str]:
        """
        Queries Meta Graph API to resolve the temporary download URL for a media asset.
        """
        endpoint = f"{self.graph_base_url}/{self.api_version}/{media_id}"
        headers = {"Authorization": f"Bearer {self.token}"}
        try:
            resp = await self.http_client.get(endpoint, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            return data.get("url")
        except Exception as e:
            logger.error("Media URL retrieval failed (%s)", type(e).__name__)
            return None

    async def download_media_bytes(self, media_id: str) -> Optional[bytes]:
        """
        Downloads binary media content (e.g. .ogg voice notes or .jpg bills) from Meta CDN.
        """
        download_url = await self.get_media_url(media_id)
        if not download_url:
            return None

        headers = {"Authorization": f"Bearer {self.token}"}
        try:
            async with self.http_client.stream("GET", download_url, headers=headers) as resp:
                resp.raise_for_status()
                data = bytearray()
                max_media_bytes = 16 * 1024 * 1024
                async for chunk in resp.aiter_bytes():
                    if len(data) + len(chunk) > max_media_bytes:
                        return None
                    data.extend(chunk)
                return bytes(data)
        except Exception as e:
            logger.error("Media download failed (%s)", type(e).__name__)
            return None

    # ==========================================================================
    # Outbound Dispatching
    # ==========================================================================

    async def dispatch_outbound(self, message: OutboundMessage, phone_number_id: Optional[str] = None) -> Optional[MetaSendResponse]:
        """
        Dispatches a canonical OutboundMessage through Meta WhatsApp Cloud API.
        """
        target_pid = phone_number_id or getattr(message, "sender_phone_id", None) or self.phone_number_id
        to_phone = message.recipient_phone.replace("+", "")
        message = message.model_copy(update={
            "text_content": _customer_brand(message.text_content),
            "interactive_body": _customer_brand(message.interactive_body),
            "interactive_header": _customer_brand(message.interactive_header),
            "interactive_footer": _customer_brand(message.interactive_footer),
        })
        
        # 1. Interactive List Card takes top precedence when list_sections is present (e.g. 10 Indian Languages picker)
        if (message.message_type == MessageType.INTERACTIVE_LIST or message.list_sections) and message.list_sections:
            return await self.send_interactive_list(
                to=to_phone,
                body_text=message.interactive_body or message.text_content or "Please select an option:",
                button_text=message.list_button_text or "Select Option 🔽",
                sections=message.list_sections,
                header_text=message.interactive_header,
                footer_text=message.interactive_footer,
                phone_number_id=target_pid,
            )

        # 2. Interactive Button Card (routes if buttons are present or type is INTERACTIVE_BUTTON)
        elif (message.message_type == MessageType.INTERACTIVE_BUTTON or message.buttons) and message.buttons:
            return await self.send_interactive_buttons(
                to=to_phone,
                body_text=message.interactive_body or message.text_content or "Please confirm:",
                buttons=message.buttons,
                header_text=message.interactive_header,
                footer_text=message.interactive_footer,
                phone_number_id=target_pid,
            )
            
        elif message.message_type == MessageType.DOCUMENT:
            media_id = getattr(message, "media_id", None)
            doc_bytes = getattr(message, "document_bytes", None)
            if not media_id and doc_bytes:
                media_id = await self.upload_media_bytes(
                    doc_bytes,
                    filename=message.document_filename or "document.pdf",
                    mime_type="application/pdf",
                    phone_number_id=target_pid,
                )
            if media_id or message.document_url:
                return await self.send_document_message(
                    to=to_phone,
                    document_url=message.document_url,
                    media_id=media_id,
                    filename=message.document_filename or "document.pdf",
                    caption=message.text_content,
                    phone_number_id=target_pid,
                )
            
        elif message.message_type == MessageType.AUDIO and message.audio_url:
            return await self.send_audio_message(
                to=to_phone,
                audio_url=message.audio_url,
                phone_number_id=target_pid,
            )

        elif message.text_content or message.interactive_body:
            return await self.send_text_message(
                to_phone,
                message.text_content or message.interactive_body or "",
                phone_number_id=target_pid,
            )

        logger.warning(f"Unsupported outbound message format: {message.message_type}")
        return None

    async def send_text_message(self, to: str, text: str, phone_number_id: Optional[str] = None) -> Optional[MetaSendResponse]:
        """
        Sends formatted text message.
        """
        payload = MetaSendMessageRequest(
            messaging_product="whatsapp",
            recipient_type="individual",
            to=to.replace("+", ""),
            type=MetaMessageType.TEXT,
            text=MetaTextPayload(body=text),
        )
        return await self._post_message(payload, phone_number_id=phone_number_id)

    async def send_interactive_buttons(
        self,
        to: str,
        body_text: str,
        buttons: List[CanonicalButton],
        header_text: Optional[str] = None,
        footer_text: Optional[str] = "Clandexis",
        phone_number_id: Optional[str] = None,
    ) -> Optional[MetaSendResponse]:
        """
        Sends 1-tap interactive confirmation buttons (up to 3 buttons supported by Meta API).
        Essential for the <85% confidence and udhaar safety gate!
        """
        meta_buttons = [
            MetaInteractiveButton(
                type="reply",
                reply=MetaInteractiveButtonReply(id=btn.id, title=btn.title[:20]),
            )
            for btn in buttons[:3]
        ]

        payload = MetaSendMessageRequest(
            messaging_product="whatsapp",
            recipient_type="individual",
            to=to.replace("+", ""),
            type=MetaMessageType.INTERACTIVE,
            interactive=MetaInteractivePayload(
                type="button",
                header=MetaInteractiveHeader(type="text", text=header_text[:60]) if header_text else None,
                body=MetaInteractiveBody(text=body_text[:1024]),
                footer=MetaInteractiveFooter(text=footer_text[:60]) if footer_text else None,
                action=MetaInteractiveAction(buttons=meta_buttons),
            ),
        )
        return await self._post_message(payload, phone_number_id=phone_number_id)

    async def send_interactive_list(
        self,
        to: str,
        body_text: str,
        button_text: str,
        sections: List[CanonicalListSection],
        header_text: Optional[str] = None,
        footer_text: Optional[str] = "Clandexis",
        phone_number_id: Optional[str] = None,
    ) -> Optional[MetaSendResponse]:
        """
        Sends native WhatsApp Interactive List (supports up to 10 rows across sections).
        Ideal for choosing from all major Indian commercial languages in a single native bottom sheet!
        """
        meta_sections = []
        total_rows = 0
        for sec in sections:
            rows = []
            for r in sec.rows:
                if total_rows >= 10:
                    break
                rows.append(MetaInteractiveRow(
                    id=r.id,
                    title=r.title[:24],
                    description=r.description[:72] if r.description else None,
                ))
                total_rows += 1
            if rows:
                meta_sections.append(MetaInteractiveSection(
                    title=sec.title[:24] if sec.title else None,
                    rows=rows,
                ))
            if total_rows >= 10:
                break

        payload = MetaSendMessageRequest(
            messaging_product="whatsapp",
            recipient_type="individual",
            to=to.replace("+", ""),
            type=MetaMessageType.INTERACTIVE,
            interactive=MetaInteractivePayload(
                type="list",
                header=MetaInteractiveHeader(type="text", text=header_text[:60]) if header_text else None,
                body=MetaInteractiveBody(text=body_text[:1024]),
                footer=MetaInteractiveFooter(text=footer_text[:60]) if footer_text else None,
                action=MetaInteractiveAction(
                    button=button_text[:20],
                    sections=meta_sections,
                ),
            ),
        )
        return await self._post_message(payload, phone_number_id=phone_number_id)

    async def upload_media_bytes(
        self,
        file_bytes: bytes,
        filename: str = "document.pdf",
        mime_type: str = "application/pdf",
        phone_number_id: Optional[str] = None,
    ) -> Optional[str]:
        """
        Uploads raw file bytes directly to Meta WhatsApp Cloud API media endpoint.
        Returns the media_id for sending as a native WhatsApp attachment.
        """
        pid = phone_number_id or self.phone_number_id or "1461651120366905"
        endpoint = f"{self.graph_base_url}/{self.api_version}/{pid}/media"
        headers = {
            "Authorization": f"Bearer {self.token}",
        }
        files = {
            "file": (filename, file_bytes, mime_type),
        }
        data = {
            "messaging_product": "whatsapp",
            "type": mime_type,
        }
        try:
            resp = await self.http_client.post(
                endpoint,
                headers=headers,
                data=data,
                files=files,
                timeout=30.0,
            )
            if resp.status_code in (200, 201):
                res_data = resp.json()
                media_id = res_data.get("id")
                logger.info("Uploaded %s bytes to Meta media storage: media_id=%s", len(file_bytes), media_id)
                return media_id
            logger.error("Meta media upload failed (%s): %s", resp.status_code, resp.text)
        except Exception as e:
            logger.error("Exception uploading media to Meta: %s", e, exc_info=True)
        return None

    async def send_document_message(
        self,
        to: str,
        document_url: Optional[str] = None,
        media_id: Optional[str] = None,
        filename: str = "invoice.pdf",
        caption: Optional[str] = None,
        phone_number_id: Optional[str] = None,
    ) -> Optional[MetaSendResponse]:
        """
        Sends PDF invoices or receipts natively via Meta Cloud API using either direct media_id or link.
        """
        doc_payload = MetaMediaPayload(
            id=media_id if media_id else None,
            link=document_url if (not media_id and document_url) else None,
            filename=filename,
            caption=caption,
        )
        payload = MetaSendMessageRequest(
            messaging_product="whatsapp",
            recipient_type="individual",
            to=to.replace("+", ""),
            type=MetaMessageType.DOCUMENT,
            document=doc_payload,
        )
        return await self._post_message(payload, phone_number_id=phone_number_id)

    async def send_audio_message(self, to: str, audio_url: str, phone_number_id: Optional[str] = None) -> Optional[MetaSendResponse]:
        """
        Sends Gemini TTS synthesized voice readback.
        """
        payload = MetaSendMessageRequest(
            messaging_product="whatsapp",
            recipient_type="individual",
            to=to.replace("+", ""),
            type=MetaMessageType.AUDIO,
            audio=MetaMediaPayload(link=audio_url),
        )
        return await self._post_message(payload, phone_number_id=phone_number_id)

    async def mark_message_as_read(self, message_id: str, phone_number_id: Optional[str] = None) -> bool:
        """
        Sends read status receipt to turn tick marks blue on WhatsApp.
        """
        pid = phone_number_id or self.phone_number_id or "1461651120366905"
        endpoint = f"{self.graph_base_url}/{self.api_version}/{pid}/messages"
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        }
        body = {
            "messaging_product": "whatsapp",
            "status": "read",
            "message_id": message_id,
        }
        try:
            resp = await self.http_client.post(endpoint, json=body, headers=headers)
            return resp.status_code == 200
        except Exception as e:
            logger.warning("Read receipt failed (%s)", type(e).__name__)
            return False

    async def _post_message(self, payload: MetaSendMessageRequest, phone_number_id: Optional[str] = None) -> Optional[MetaSendResponse]:
        """
        Internal POST call to Meta Graph API messages endpoint.
        """
        pid = phone_number_id or self.phone_number_id or "1461651120366905"
        endpoint = f"{self.graph_base_url}/{self.api_version}/{pid}/messages"
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        }
        try:
            req_content = payload.model_dump_json(exclude_none=True, by_alias=True)
            logger.info("Dispatching Meta message to %s (type=%s)", payload.to, payload.type)
            resp = await self.http_client.post(
                endpoint,
                content=req_content,
                headers=headers,
            )
            logger.info("Meta Graph API response (HTTP %s): %s", resp.status_code, resp.text)
            if resp.status_code >= 400:
                logger.error("Meta Graph API error (HTTP %s): %s", resp.status_code, resp.text)
                return None
            return MetaSendResponse.model_validate(resp.json())
        except Exception as e:
            logger.error("Meta dispatch failed (%s): %s", type(e).__name__, e, exc_info=True)
            return None
