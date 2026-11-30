"""
Test Suite for WhatsApp Merchant Onboarding Workflow & State Machine.
Verifies:
- 10 Indian language selection using WhatsApp Interactive List message (no UK flag).
- Frictionless language selection transitioning directly to MSME details (no PIN friction).
- Multi-modal MSME collection (Text, Document/Photo OCR, WhatsApp Flows JSON, and Vernacular Voice Notes).
- Voice note audio extraction of shop name and city (e.g. Guntur).
- Data retention when tapping 'Edit Details' during review.
- Deterministic MSME format & checksum validation before generating confirmation card.
- 1-tap confirmation card click and merchant activation.
"""

import pytest
from app.services.merchant_onboarding import (
    MerchantOnboardingService,
    OnboardingSession,
    OnboardingStep,
)
from models.canonical import (
    ChannelType,
    InboundMessage,
    MessageType,
)


@pytest.mark.asyncio
async def test_dynamic_language_detection_and_picker():
    service = MerchantOnboardingService(sessions={})
    phone = "+919876500001"

    # 1. User texts in Telugu script / greeting
    msg1 = InboundMessage(
        message_id="msg_01",
        tenant_id=phone,
        sender_phone=phone,
        message_type=MessageType.TEXT,
        text_content="నమస్కారం! మా షాపు రిజిస్టర్ చేయాలి",
    )

    out1 = await service.handle_onboarding_message(msg1)
    session = service.get_session(phone)

    assert session.step == OnboardingStep.AWAITING_LANGUAGE
    assert session.preferred_language == "te"
    assert out1.message_type == MessageType.INTERACTIVE_LIST
    assert out1.list_sections is not None
    assert len(out1.list_sections[0].rows) == 3
    # Check that only Telugu, Hindi, and English are present without UK flags
    row_ids = [r.id for r in out1.list_sections[0].rows]
    assert row_ids == ["LANG_TE", "LANG_HI", "LANG_EN"]
    for r in out1.list_sections[0].rows:
        assert "🇬🇧" not in r.title


@pytest.mark.asyncio
async def test_frictionless_language_selection_no_pin():
    service = MerchantOnboardingService(sessions={})
    phone = "+919876500002"

    # User selects Telugu via 1-tap list item or button
    msg_lang = InboundMessage(
        message_id="msg_02",
        tenant_id=phone,
        sender_phone=phone,
        message_type=MessageType.INTERACTIVE_BUTTON,
        interactive_id="LANG_TE",
    )

    out_lang = await service.handle_onboarding_message(msg_lang)
    session = service.get_session(phone)

    # Directly proceeds to MSME details without PIN friction and without asking for Udyam/GST
    assert session.preferred_language == "te"
    assert session.step == OnboardingStep.AWAITING_MSME_DETAILS
    assert "మీ వ్యాపార వివరాలు నమోదు చేయండి" in (out_lang.text_content or "")
    assert "Udyam" not in (out_lang.text_content or "")
    assert "GST" not in (out_lang.text_content or "")


@pytest.mark.asyncio
async def test_msme_collection_via_voice_note():
    service = MerchantOnboardingService(sessions={})
    phone = "+919876500007"
    session = service.get_session(phone)
    session.step = OnboardingStep.AWAITING_MSME_DETAILS
    session.preferred_language = "te"

    # Merchant sends audio voice note in Telugu mentioning Guntur
    msg_voice = InboundMessage(
        message_id="msg_audio_01",
        tenant_id=phone,
        sender_phone=phone,
        message_type=MessageType.AUDIO,
        media_id="voice_note_123",
        media_mime_type="audio/ogg",
    )

    async def mock_extract(media_bytes, lang="te"):
        return {
            "business_name": "Sri Balaji Handlooms",
            "owner_name": "Balaji",
            "address": "Guntur, Andhra Pradesh",
            "detected_language": "te",
        }
    service._extract_from_audio = mock_extract

    out_card = await service.handle_onboarding_message(msg_voice, media_bytes=b"sample_ogg_voice_bytes")

    assert session.step == OnboardingStep.AWAITING_CONFIRMATION
    assert session.business_name == "Sri Balaji Handlooms"
    assert "Guntur" in (session.business_address or "")
    assert out_card.message_type == MessageType.INTERACTIVE_BUTTON
    assert "వ్యాపార వివరాల నిర్ధారణ" in (out_card.interactive_header or "")


@pytest.mark.asyncio
async def test_msme_edit_details_retains_data():
    service = MerchantOnboardingService(sessions={})
    phone = "+919876500008"
    session = service.get_session(phone)
    session.step = OnboardingStep.AWAITING_CONFIRMATION
    session.preferred_language = "te"
    session.business_name = "Sri Lakshmi Handlooms"
    session.owner_name = "Ramesh"
    session.business_address = "Guntur, Andhra Pradesh"

    # Merchant taps 'Edit Details' (మార్చు)
    msg_edit = InboundMessage(
        message_id="msg_edit_01",
        tenant_id=phone,
        sender_phone=phone,
        message_type=MessageType.INTERACTIVE_BUTTON,
        interactive_id="MSME_ONBOARD_EDIT",
    )

    out_edit = await service.handle_onboarding_message(msg_edit)

    # Step transitions to AWAITING_MSME_DETAILS while retaining gathered info
    assert session.step == OnboardingStep.AWAITING_MSME_DETAILS
    assert session.business_name == "Sri Lakshmi Handlooms"
    assert session.owner_name == "Ramesh"
    assert "భద్రంగా ఉన్నాయి" in (out_edit.text_content or "")


@pytest.mark.asyncio
async def test_msme_collection_via_text_and_confirmation_card(monkeypatch):
    service = MerchantOnboardingService(sessions={})
    phone = "+919876500003"
    session = service.get_session(phone)
    session.step = OnboardingStep.AWAITING_MSME_DETAILS
    session.preferred_language = "te"

    async def mock_extract_text(input_text):
        return {
            "business_name": "Sri Venkateswara Handlooms",
            "owner_name": "K Rajaiah",
            "upi_vpa": "srivenkateswara@upi",
            "address": "Guntur, Andhra Pradesh",
        }

    monkeypatch.setattr(service, "_extract_from_text_with_gemini", mock_extract_text)

    # User sends details as conversational text mentioning Guntur
    msg_details = InboundMessage(
        message_id="msg_04",
        tenant_id=phone,
        sender_phone=phone,
        message_type=MessageType.TEXT,
        text_content=(
            "Shop: Sri Venkateswara Handlooms, Owner: K Rajaiah, "
            "UPI: srivenkateswara@upi, Address: Guntur, Andhra Pradesh"
        ),
    )

    out_card = await service.handle_onboarding_message(msg_details)

    assert session.step == OnboardingStep.AWAITING_CONFIRMATION
    assert session.business_name == "Sri Venkateswara Handlooms"
    assert session.owner_name == "K Rajaiah"
    assert session.upi_vpa == "srivenkateswara@upi"
    assert "Guntur" in (session.business_address or "")
    assert "ఐచ్ఛికం" in (out_card.interactive_body or "")

    assert out_card.message_type == MessageType.INTERACTIVE_BUTTON
    assert "వ్యాపార వివరాల నిర్ధారణ" in (out_card.interactive_header or "")
    btn_ids = [b.id for b in (out_card.buttons or [])]
    assert any(btn_id.startswith("MSME_ONBOARD_CONFIRM_") for btn_id in btn_ids)
    assert any(btn_id.startswith("MSME_ONBOARD_EDIT_") for btn_id in btn_ids)


@pytest.mark.asyncio
async def test_natural_language_shop_name_uses_structured_extraction(monkeypatch):
    service = MerchantOnboardingService(sessions={})
    phone = "+919876500009"
    session = service.get_session(phone)
    session.step = OnboardingStep.AWAITING_MSME_DETAILS
    text = "shop name is sivasai textiles in guntur"
    model_inputs = []

    async def mock_extract(input_text):
        model_inputs.append(input_text)
        return {
            "business_name": "Sivasai Textiles",
            "address": "Guntur, Andhra Pradesh",
        }

    monkeypatch.setattr(service, "_extract_from_text_with_gemini", mock_extract)
    msg = InboundMessage(
        message_id="msg_natural_language_shop_name",
        tenant_id=phone,
        sender_phone=phone,
        message_type=MessageType.TEXT,
        text_content=text,
    )

    out = await service.handle_onboarding_message(msg)

    assert model_inputs == [text]
    assert session.business_name == "Sivasai Textiles"
    assert session.business_address == "Guntur, Andhra Pradesh"
    assert out.message_type == MessageType.INTERACTIVE_BUTTON


@pytest.mark.asyncio
async def test_msme_collection_via_image_with_caption_uses_multimodal_ocr(monkeypatch):
    service = MerchantOnboardingService(sessions={})
    phone = "+919876500012"
    session = service.get_session(phone)
    session.step = OnboardingStep.AWAITING_MSME_DETAILS
    session.preferred_language = "en"
    image_calls = []

    async def mock_extract_image(media_bytes, mime_type=None, caption=None):
        image_calls.append((media_bytes, mime_type))
        return {
            "business_name": "Balaji Silk House",
            "owner_name": "Suresh",
            "address": "Hyderabad",
        }

    monkeypatch.setattr(service, "_extract_from_image", mock_extract_image)
    msg = InboundMessage(
        message_id="msg_img_caption",
        tenant_id=phone,
        sender_phone=phone,
        message_type=MessageType.IMAGE,
        media_id="img_123",
        media_mime_type="image/jpeg",
        text_content="my visiting card",
    )

    out = await service.handle_onboarding_message(msg, media_bytes=b"fake_jpeg_bytes")

    assert image_calls == [(b"fake_jpeg_bytes", "image/jpeg")]
    assert session.step == OnboardingStep.AWAITING_CONFIRMATION
    assert session.business_name == "Balaji Silk House"
    assert "Optional:" in (out.interactive_body or "")


@pytest.mark.asyncio
async def test_activated_merchant_edit_button_does_not_enter_confirmation(monkeypatch):
    service = MerchantOnboardingService(sessions={})
    monkeypatch.setattr(service, "_merchant_is_registered", lambda phone: True)
    phone = "+919876500010"
    session = service.get_session(phone)
    session.step = OnboardingStep.AWAITING_CONFIRMATION
    session.confirmation_nonce = "1111111111111111"
    session.business_name = "Sivasai Textiles"
    msg_edit = InboundMessage(
        message_id="msg_stale_edit_after_activation",
        tenant_id=phone,
        sender_phone=phone,
        message_type=MessageType.INTERACTIVE_BUTTON,
        interactive_id="MSME_ONBOARD_EDIT_2222222222222222",
    )

    out = await service.handle_onboarding_message(msg_edit)

    assert session.step == OnboardingStep.COMPLETED
    assert "already active" in (out.text_content or "")
    assert "Invalid confirmation button" not in (out.text_content or "")


@pytest.mark.asyncio
async def test_completed_persisted_session_does_not_render_missing_business_name(monkeypatch):
    from config import settings
    monkeypatch.setattr(settings, "DATABASE_BACKEND", "firestore")

    phone = "+919876500011"
    session = OnboardingSession.from_dict(
        {"phone": phone, "step": "COMPLETED", "preferred_language": "en"},
        phone,
    )
    service = MerchantOnboardingService(sessions={phone: session})
    msg = InboundMessage(
        message_id="msg_after_persisted_activation",
        tenant_id=phone,
        sender_phone=phone,
        message_type=MessageType.TEXT,
        text_content="hello",
    )

    out = await service.handle_onboarding_message(msg)

    assert "already active" in (out.text_content or "")
    assert "None" not in (out.text_content or "")


@pytest.mark.asyncio
async def test_msme_collection_via_flow_json():
    service = MerchantOnboardingService(sessions={})
    phone = "+919876500004"
    session = service.get_session(phone)
    session.step = OnboardingStep.AWAITING_MSME_DETAILS
    session.preferred_language = "hi"

    # User submits WhatsApp Flow JSON
    flow_json = (
        '{"business_name": "Surat Silk Mills", "owner_name": "Dinesh Bhai", '
        '"gstin": "27AAPFU0939F1ZV", "udyam_reg_no": "UDYAM-GJ-01-0001234", '
        '"address": "Ring Road, Surat, Gujarat", "pincode": "395002", "upi_vpa": "suratsilk@icici"}'
    )
    msg_flow = InboundMessage(
        message_id="msg_flow_01",
        tenant_id=phone,
        sender_phone=phone,
        message_type=MessageType.TEXT,
        text_content=flow_json,
    )

    out_card = await service.handle_onboarding_message(msg_flow)

    assert session.step == OnboardingStep.AWAITING_CONFIRMATION
    assert session.business_name == "Surat Silk Mills"
    assert session.owner_name == "Dinesh Bhai"
    assert session.udyam_reg_no == "UDYAM-GJ-01-0001234"
    assert "व्यापार विवरण की पुष्टि" in (out_card.interactive_header or "")


@pytest.mark.asyncio
async def test_confirmation_card_approval_completes_onboarding(monkeypatch):
    from config import settings
    monkeypatch.setattr(settings, "DATABASE_BACKEND", "firestore")
    monkeypatch.setattr(settings, "DATABASE_URL", "")
    service = MerchantOnboardingService(sessions={})
    phone = "+919876500006"
    session = service.get_session(phone)
    session.step = OnboardingStep.AWAITING_CONFIRMATION
    session.preferred_language = "te"
    session.business_name = "Sri Lakshmi Handlooms"

    # User clicks Confirm & Activate button
    msg_confirm = InboundMessage(
        message_id="msg_btn_confirm",
        tenant_id=phone,
        sender_phone=phone,
        message_type=MessageType.INTERACTIVE_BUTTON,
        interactive_id="MSME_ONBOARD_CONFIRM",
    )

    out_final = await service.handle_onboarding_message(msg_confirm)

    assert session.step == OnboardingStep.COMPLETED
    assert "అభినందనలు!" in (out_final.text_content or "")
    assert "ముందుగా మీ వద్ద ఉన్న స్టాక్‌ను నమోదు చేయండి" in (out_final.text_content or "")
    assert "45 గద్వాల్ చీరలు" in (out_final.text_content or "")


@pytest.mark.asyncio
async def test_user_explicit_reset_command_restarts_onboarding():
    service = MerchantOnboardingService(sessions={})
    phone = "+919876500007"
    session = service.get_session(phone)
    session.step = OnboardingStep.COMPLETED
    session.business_name = "Old Business"

    msg_reset = InboundMessage(
        message_id="msg_reset",
        tenant_id=phone,
        sender_phone=phone,
        message_type=MessageType.TEXT,
        text_content="reset",
    )

    out = await service.handle_onboarding_message(msg_reset)
    fresh_session = service.get_session(phone)

    assert fresh_session.step == OnboardingStep.AWAITING_LANGUAGE
    assert out.message_type == MessageType.INTERACTIVE_LIST
    assert "Old Business" not in (out.text_content or "")


@pytest.mark.asyncio
async def test_completed_session_resets_if_merchant_deleted_from_db(monkeypatch):
    from config import settings
    monkeypatch.setattr(settings, "DATABASE_BACKEND", "postgres")
    monkeypatch.setattr(settings, "DATABASE_URL", "postgresql://user:pass@localhost:5432/db")

    import app.services.whatsapp_identity as wi
    monkeypatch.setattr(wi, "resolve_phone", lambda phone: None)

    service = MerchantOnboardingService(sessions={})
    phone = "+919876500008"
    session = service.get_session(phone)
    session.step = OnboardingStep.COMPLETED
    session.business_name = "Sai Textiles"

    # Merchant was deleted from DB, so user sends "hi" or "20shirts"
    msg_hi = InboundMessage(
        message_id="msg_hi_after_delete",
        tenant_id=phone,
        sender_phone=phone,
        message_type=MessageType.TEXT,
        text_content="hi",
    )

    out = await service.handle_onboarding_message(msg_hi)
    session_after = service.get_session(phone)

    # Must auto-reset instead of returning "Your business Sai Textiles is already active"
    assert session_after.step == OnboardingStep.AWAITING_LANGUAGE
    assert out.message_type == MessageType.INTERACTIVE_LIST
    assert "is already active" not in (out.text_content or "")


@pytest.mark.asyncio
async def test_image_with_caption_still_runs_ocr(monkeypatch):
    service = MerchantOnboardingService(sessions={})
    phone = "+919876500012"
    session = service.get_session(phone)
    session.step = OnboardingStep.AWAITING_MSME_DETAILS
    session.preferred_language = "en"

    ocr_calls = []

    async def mock_image_ocr(media_bytes, mime_type=None, caption=None):
        ocr_calls.append((media_bytes, mime_type, caption))
        return {
            "business_name": "Sri Sai Silk House",
            "owner_name": "Venkatesh",
            "gstin": "27AAPFU0939F1ZV",
            "address": "Guntur, Andhra Pradesh",
            "pincode": "522002",
        }

    async def fail_if_called(text):
        raise AssertionError(f"Text LLM fallback should not run when OCR provides business_name: {text}")

    monkeypatch.setattr(service, "_extract_from_image", mock_image_ocr)
    monkeypatch.setattr(service, "_extract_from_text_with_gemini", fail_if_called)

    msg = InboundMessage(
        message_id="msg_img_caption_01",
        tenant_id=phone,
        sender_phone=phone,
        message_type=MessageType.IMAGE,
        media_id="img_123",
        media_mime_type="image/jpeg",
        text_content="Here is my visiting card in Guntur, GSTIN: 27AAPFU0939F1ZV",
    )

    out = await service.handle_onboarding_message(msg, media_bytes=b"\xff\xd8\xff\xe0fakejpeg")

    assert len(ocr_calls) == 1
    assert ocr_calls[0][2] == msg.text_content
    assert session.step == OnboardingStep.AWAITING_CONFIRMATION
    assert session.business_name == "Sri Sai Silk House"
    assert session.owner_name == "Venkatesh"
    assert session.gstin == "27AAPFU0939F1ZV"
    assert session.business_address == "Guntur, Andhra Pradesh"
    assert out.message_type == MessageType.INTERACTIVE_BUTTON


@pytest.mark.asyncio
async def test_document_with_caption_still_runs_ocr(monkeypatch):
    service = MerchantOnboardingService(sessions={})
    phone = "+919876500013"
    session = service.get_session(phone)
    session.step = OnboardingStep.AWAITING_MSME_DETAILS
    session.preferred_language = "en"

    ocr_calls = []

    async def mock_doc_ocr(media_bytes, mime_type=None, caption=None):
        ocr_calls.append((media_bytes, mime_type, caption))
        return {
            "business_name": "Kaveri Handlooms",
            "udyam_reg_no": "UDYAM-AP-01-0001234",
            "upi_vpa": "kaveri@upi",
        }

    monkeypatch.setattr(service, "_extract_from_image", mock_doc_ocr)

    msg = InboundMessage(
        message_id="msg_doc_caption_01",
        tenant_id=phone,
        sender_phone=phone,
        message_type=MessageType.DOCUMENT,
        media_id="doc_123",
        media_mime_type="application/pdf",
        text_content="UPI: kaveri@upi",
    )

    out = await service.handle_onboarding_message(msg, media_bytes=b"%PDF-1.4\n...")

    assert len(ocr_calls) == 1
    assert ocr_calls[0][2] == msg.text_content
    assert session.step == OnboardingStep.AWAITING_CONFIRMATION
    assert session.business_name == "Kaveri Handlooms"
    assert session.udyam_reg_no == "UDYAM-AP-01-0001234"
    assert session.upi_vpa == "kaveri@upi"
    assert out.message_type == MessageType.INTERACTIVE_BUTTON


@pytest.mark.asyncio
async def test_image_with_caption_falls_back_to_caption_when_ocr_empty(monkeypatch):
    service = MerchantOnboardingService(sessions={})
    phone = "+919876500014"
    session = service.get_session(phone)
    session.step = OnboardingStep.AWAITING_MSME_DETAILS
    session.preferred_language = "en"

    async def mock_empty_ocr(media_bytes, mime_type=None, caption=None):
        return {}

    monkeypatch.setattr(service, "_extract_from_image", mock_empty_ocr)
    async def mock_caption(text):
        assert "Fallback Textiles" in text
        return {"business_name": "Fallback Textiles", "address": "Surat"}

    monkeypatch.setattr(service, "_extract_from_text_with_gemini", mock_caption)

    msg = InboundMessage(
        message_id="msg_img_caption_fallback",
        tenant_id=phone,
        sender_phone=phone,
        message_type=MessageType.IMAGE,
        media_id="img_blurry",
        media_mime_type="image/jpeg",
        text_content="Shop: Fallback Textiles, Address: Surat, Gujarat",
    )

    out = await service.handle_onboarding_message(msg, media_bytes=b"\xff\xd8\xff\xe0blurry")

    assert session.step == OnboardingStep.AWAITING_CONFIRMATION
    assert session.business_name == "Fallback Textiles"
    assert session.business_address == "Surat"
    assert out.message_type == MessageType.INTERACTIVE_BUTTON


@pytest.mark.asyncio
async def test_image_with_caption_and_missing_mime_infers_mime_for_ocr(monkeypatch):
    from types import SimpleNamespace
    from google.genai import types

    captured_calls = []

    class FakeModels:
        def generate_content(self, *, model, contents, config):
            captured_calls.append(contents)
            return SimpleNamespace(
                text='{"business_name": "Ananya Silks", "owner_name": "Lakshmi", "gstin": "27AAPFU0939F1ZV"}'
            )

    import app.utils.client as client_mod

    monkeypatch.setattr(client_mod, "get_genai_client", lambda: SimpleNamespace(models=FakeModels()))

    service = MerchantOnboardingService(sessions={})
    phone = "+919876500015"
    session = service.get_session(phone)
    session.step = OnboardingStep.AWAITING_MSME_DETAILS
    session.preferred_language = "en"

    msg = InboundMessage(
        message_id="msg_img_caption_nomime",
        tenant_id=phone,
        sender_phone=phone,
        message_type=MessageType.IMAGE,
        media_id="img_nomime",
        media_mime_type=None,
        text_content="GSTIN: 27AAPFU0939F1ZV",
    )

    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    out = await service.handle_onboarding_message(msg, media_bytes=png_bytes)

    assert len(captured_calls) == 1
    parts = [item for item in captured_calls[0] if isinstance(item, types.Part)]
    assert len(parts) == 1
    assert parts[0].inline_data.mime_type == "image/png"
    assert "GSTIN: 27AAPFU0939F1ZV" in captured_calls[0][-1]
    assert session.business_name == "Ananya Silks"
    assert session.owner_name == "Lakshmi"
    assert session.gstin == "27AAPFU0939F1ZV"
    assert out.message_type == MessageType.INTERACTIVE_BUTTON



@pytest.mark.asyncio
async def test_invalid_gstin_blocks_confirmation_card(monkeypatch):
    service = MerchantOnboardingService(sessions={})
    async def mock_details(text):
        return {"business_name": "Invalid GST Shop", "gstin": "99AAPFU0939F1ZV"}

    monkeypatch.setattr(service, "_extract_from_text_with_gemini", mock_details)
    phone = "+919876500016"
    session = service.get_session(phone)
    session.step = OnboardingStep.AWAITING_MSME_DETAILS
    session.preferred_language = "en"

    # State code 99 is invalid (valid Indian state codes are 01-38, 97)
    msg = InboundMessage(
        message_id="msg_bad_gstin",
        tenant_id=phone,
        sender_phone=phone,
        message_type=MessageType.TEXT,
        text_content="Shop: Invalid GST Shop, GSTIN: 99AAPFU0939F1ZV",
    )

    out = await service.handle_onboarding_message(msg)

    assert session.step == OnboardingStep.AWAITING_MSME_DETAILS
    assert session.confirmation_nonce is None
    assert out.message_type == MessageType.TEXT
    assert "Please correct the following details" in (out.text_content or "")
    assert "GSTIN" in (out.text_content or "")
