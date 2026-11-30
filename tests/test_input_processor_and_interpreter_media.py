"""Regression tests for media MIME detection without mime_type in InputProcessor and InterpreterService."""

from types import SimpleNamespace
import pytest
from google.genai import types

from app.pipeline import PipelineService
from app.services.input_processor import InputProcessor
from app.services.interpreter import InterpreterService
from app.utils.media import detect_mime_type, detect_mime_type_from_bytes


@pytest.mark.parametrize(
    "sample_bytes,expected_mime,expected_media_type",
    [
        (b"\xff\xd8\xff\xe0\x00\x10JFIF", "image/jpeg", "image"),
        (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR", "image/png", "image"),
        (b"RIFF\x00\x00\x00\x00WEBP", "image/webp", "image"),
        (b"GIF89a\x01\x00\x01\x00", "image/gif", "image"),
        (b"BM\x00\x00\x00\x00", "image/bmp", "image"),
        (b"II*\x00\x08\x00\x00\x00", "image/tiff", "image"),
        (b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00", "image/heic", "image"),
        (b"%PDF-1.7\n1 0 obj\n", "application/pdf", "document"),
        (b"OggS\x00\x02\x00\x00\x00\x00\x00\x00\x00\x00", "audio/ogg", "voice"),
        (b"ID3\x04\x00\x00\x00\x00\x00\x00", "audio/mp3", "voice"),
        (b"RIFF\x24\x00\x00\x00WAVEfmt ", "audio/wav", "voice"),
        (b"fLaC\x00\x00\x00\x22", "audio/flac", "voice"),
        (b"#!AMR\n", "audio/amr", "voice"),
        (b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81", "audio/webm", "voice"),
        (b"\xff\xf1\x50\x80\x00\x1f\xfc", "audio/aac", "voice"),
        (b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00", "audio/m4a", "voice"),
    ],
)
def test_input_processor_classifies_media_bytes_without_mime_type(
    sample_bytes, expected_mime, expected_media_type
):
    processor = InputProcessor()
    payload, returned_bytes, detected_mime = processor.process(
        merchant_id="merchant_1",
        media_bytes=sample_bytes,
        mime_type=None,
    )

    assert returned_bytes == sample_bytes
    assert detected_mime == expected_mime
    assert payload.media_type == expected_media_type


def test_input_processor_overrides_generic_octet_stream_with_magic_bytes():
    processor = InputProcessor()
    pdf_bytes = b"%PDF-1.4\n%..."
    payload, _, detected_mime = processor.process(
        merchant_id="merchant_2",
        media_bytes=pdf_bytes,
        mime_type="application/octet-stream",
    )

    assert detected_mime == "application/pdf"
    assert payload.media_type == "document"


def test_input_processor_unknown_bytes_without_mime_falls_back_to_media():
    processor = InputProcessor()
    payload, _, detected_mime = processor.process(
        merchant_id="merchant_3",
        media_bytes=b"completely-unknown-binary-payload",
        mime_type=None,
    )

    assert detected_mime is None
    assert payload.media_type == "media"


def test_detect_mime_type_path_without_extension_uses_magic_bytes(tmp_path):
    no_ext_file = tmp_path / "whatsapp_media_blob"
    no_ext_file.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")

    assert detect_mime_type(no_ext_file) == "image/png"
    assert detect_mime_type_from_bytes(b"") is None


def test_interpreter_includes_media_bytes_when_mime_type_is_none():
    captured_calls = []

    class FakeModels:
        def generate_content(self, *, model, contents, config):
            captured_calls.append({"model": model, "contents": contents, "config": config})
            return SimpleNamespace(text='{"transactions": []}')

    interpreter = InterpreterService.__new__(InterpreterService)
    interpreter.model_name = "gemini-3.8-flash"
    interpreter.demo = False
    interpreter.client = SimpleNamespace(models=FakeModels())

    jpeg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF"
    res = interpreter.interpret(raw_text="Bill photo", media_bytes=jpeg_bytes, mime_type=None)

    assert res.transactions == []
    assert len(captured_calls) == 1
    contents = captured_calls[0]["contents"]
    parts = [item for item in contents if isinstance(item, types.Part)]
    assert len(parts) == 1
    assert parts[0].inline_data.mime_type == "image/jpeg"
    assert parts[0].inline_data.data == jpeg_bytes


def test_interpreter_skips_unrecognized_bytes_without_mime_type():
    captured_calls = []

    class FakeModels:
        def generate_content(self, *, model, contents, config):
            captured_calls.append({"model": model, "contents": contents, "config": config})
            return SimpleNamespace(text='{"transactions": []}')

    interpreter = InterpreterService.__new__(InterpreterService)
    interpreter.model_name = "gemini-3.8-flash"
    interpreter.demo = False
    interpreter.client = SimpleNamespace(models=FakeModels())

    res = interpreter.interpret(raw_text="Hello", media_bytes=b"unknown-binary", mime_type=None)

    assert res.transactions == []
    assert len(captured_calls) == 1
    contents = captured_calls[0]["contents"]
    parts = [item for item in contents if isinstance(item, types.Part)]
    assert parts == []


@pytest.mark.parametrize("raw_mime", ["APPLICATION/OCTET-STREAM; charset=binary", "   "])
def test_input_processor_normalizes_whitespace_and_parameterized_generic_mime(raw_mime):
    processor = InputProcessor()
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    payload, _, detected_mime = processor.process(
        merchant_id="merchant_norm",
        media_bytes=png_bytes,
        mime_type=raw_mime,
    )

    assert detected_mime == "image/png"
    assert payload.media_type == "image"


def test_interpreter_media_path_overrides_generic_octet_stream_and_skips_unknown(tmp_path):
    captured_calls = []

    class FakeModels:
        def generate_content(self, *, model, contents, config):
            captured_calls.append({"model": model, "contents": contents, "config": config})
            return SimpleNamespace(text='{"transactions": []}')

    interpreter = InterpreterService.__new__(InterpreterService)
    interpreter.model_name = "gemini-3.8-flash"
    interpreter.demo = False
    interpreter.client = SimpleNamespace(models=FakeModels())

    img_file = tmp_path / "blob_no_ext"
    img_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF"
    img_file.write_bytes(img_bytes)

    interpreter.interpret(
        raw_text="Bill",
        media_path=img_file,
        mime_type="application/octet-stream",
    )
    parts_1 = [item for item in captured_calls[0]["contents"] if isinstance(item, types.Part)]
    assert len(parts_1) == 1
    assert parts_1[0].inline_data.mime_type == "image/jpeg"

    unknown_file = tmp_path / "unknown_blob"
    unknown_file.write_bytes(b"opaque-binary-data")
    interpreter.interpret(raw_text="Bill", media_path=unknown_file, mime_type=None)
    parts_2 = [item for item in captured_calls[1]["contents"] if isinstance(item, types.Part)]
    assert parts_2 == []


def test_pipeline_process_and_interpret_with_media_bytes_and_none_mime():
    captured_calls = []

    class FakeModels:
        def generate_content(self, *, model, contents, config):
            captured_calls.append({"model": model, "contents": contents, "config": config})
            return SimpleNamespace(
                text=(
                    '{"transactions": [{'
                    '"schema_version": "1.1",'
                    '"transaction_type": "sale",'
                    '"item_name": "Rice",'
                    '"total_amount": 500.0,'
                    '"payments": [{"amount": 500.0, "method": "cash"}],'
                    '"confidence": 0.95,'
                    '"needs_clarification": false'
                    '}]}'
                )
            )

    pipeline = PipelineService.__new__(PipelineService)
    pipeline.input_processor = InputProcessor()
    interpreter = InterpreterService.__new__(InterpreterService)
    interpreter.model_name = "gemini-3.8-flash"
    interpreter.demo = False
    interpreter.client = SimpleNamespace(models=FakeModels())
    pipeline.interpreter = interpreter
    from app.services.validator import BusinessValidator
    pipeline.validator = BusinessValidator()

    jpeg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF"
    result = pipeline.process_and_interpret(
        merchant_id="merchant_e2e",
        raw_text="Sold rice for 500 cash",
        media_bytes=jpeg_bytes,
        mime_type=None,
    )

    assert result.input_metadata.media_type == "image"
    assert len(result.extraction.transactions) == 1
    assert result.extraction.transactions[0].total_amount == 500.0
    parts = [item for item in captured_calls[0]["contents"] if isinstance(item, types.Part)]
    assert len(parts) == 1
    assert parts[0].inline_data.mime_type == "image/jpeg"
    assert parts[0].inline_data.data == jpeg_bytes



def test_orchestrator_does_not_false_cancel_or_invoice_on_payment_text(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from app.schemas.transaction import TransactionCandidate
    from app.services import confirmation as conf_mod
    from app.services.confirmation import ConfirmationService
    from tests.confirmation_stub import LedgerStub
    import agent_orchestrator.orchestrator as orch
    from models.canonical import InboundMessage, MessageType

    ledger = LedgerStub()
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    conf = ConfirmationService(ledger, clock=lambda: now)
    monkeypatch.setattr(conf_mod, "_service", conf)

    # Stage an active candidate awaiting clarification
    from app.services.confirmation import AuthenticatedMerchant
    m = AuthenticatedMerchant("m_test", actor_phone="+919876543210")
    staged = conf.stage(
        m,
        "evt_seed",
        0,
        TransactionCandidate(
            transaction_type="sale",
            buyer_name="Raju",
            items=[{"item_name": "Shirt", "quantity": 2}],
            needs_clarification=True,
            missing_fields=["unit_price", "payment_details"],
            validation_status="NEEDS_REVIEW",
        ),
    )

    # Stub pipeline & decision service so no external Gemini call occurs
    captured_raw = []

    class FakePipeline:
        def process_and_interpret(self, *, merchant_id, message_id, raw_text=None, **kwargs):
            captured_raw.append(raw_text)
            from app.schemas.transaction import ExtractionResponse, ProcessedInputPayload
            from app.schemas.transaction import ProcessingResult
            return ProcessingResult(
                input_metadata=ProcessedInputPayload(
                    merchant_id=merchant_id,
                    message_id=message_id,
                    idempotency_key="k1",
                    is_duplicate=False,
                    media_type="text",
                    raw_text=raw_text,
                ),
                extraction=ExtractionResponse(
                    transactions=[
                        TransactionCandidate(
                            transaction_type="sale",
                            buyer_name="Raju",
                            items=[{"item_name": "Shirt", "quantity": 2, "unit_price": 250.0, "line_total": 500.0}],
                            total_amount=500.0,
                            amount_paid=0.0,
                            credit_amount=500.0,
                            payment_status="unpaid",
                            validation_status="ACCEPTED",
                        )
                    ]
                ),
            )

    monkeypatch.setattr(orch, "pipeline", FakePipeline())
    from app.services.decision_service import DecisionService
    monkeypatch.setattr(
        DecisionService,
        "classify_merchant_intent",
        lambda self, text, has_active_candidate=False: {"intent": "clarify_field", "confidence": 0.9},
    )

    conv = {"active_candidate_id": staged.candidate_id}
    # Phrase containing "नहीं" and "bill 500" must NOT cancel or trigger invoice download
    msg = InboundMessage(
        message_id="msg_clarify_nahi",
        tenant_id="m_test",
        sender_phone="+919876543210",
        message_type=MessageType.TEXT,
        text_content="bill 500, Raju ने पैसे नहीं दिए",
    )
    _, outbound = orch.orchestrate_inbound_message(msg, conversation=conv)

    assert len(captured_raw) == 1
    assert ledger.get_candidate("m_test", staged.candidate_id).status == "AWAITING_CONFIRMATION"
    assert "Cancelled" not in (outbound.text_content or "")
