"""Committed-sale PDF generation, independent of ledger writes and Meta delivery."""
from datetime import date
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
from itertools import groupby
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from typing import Literal, Protocol
from unicodedata import normalize
from xml.sax.saxutils import escape

from pydantic import BaseModel, ConfigDict, Field, model_validator
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, KeepTogether

from app.services.confirmation import AuthenticatedMerchant


class InvoiceItem(BaseModel):
    model_config = ConfigDict(frozen=True, allow_inf_nan=False)
    name: str = Field(min_length=1)
    quantity: Decimal = Field(gt=0)
    unit: str = "pieces"
    unit_price: Decimal = Field(ge=0, decimal_places=2)
    discount: Decimal = Field(default=Decimal("0"), ge=0, decimal_places=2)
    line_total: Decimal = Field(ge=0, decimal_places=2)

    @model_validator(mode="after")
    def reconcile(self):
        if self.quantity * self.unit_price - self.discount != self.line_total:
            raise ValueError("Committed item amounts do not reconcile")
        return self


class CommittedSale(BaseModel):
    """Read model supplied from persisted data, never from extractor output.

    These invoice fields are deliberately separate from the existing database
    schema. The ledger adapter must join the committed sale and party snapshots.
    """
    model_config = ConfigDict(frozen=True, allow_inf_nan=False)
    merchant_id: str = Field(min_length=1)
    transaction_id: str = Field(min_length=1)
    status: Literal["COMMITTED"]
    intent: Literal["SALE_INVOICE"]
    merchant_name: str = Field(min_length=1)
    merchant_address: str = ""
    buyer_name: str = Field(min_length=1)
    buyer_address: str = ""
    invoice_number: str = Field(min_length=1)
    invoice_date: date
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    items: tuple[InvoiceItem, ...] = Field(min_length=1)
    subtotal: Decimal = Field(ge=0, decimal_places=2)
    discount: Decimal = Field(default=Decimal("0"), ge=0, decimal_places=2)
    tax: Decimal = Field(default=Decimal("0"), ge=0, decimal_places=2)
    total: Decimal = Field(ge=0, decimal_places=2)
    paid: Decimal = Field(ge=0, decimal_places=2)
    due: Decimal = Field(ge=0, decimal_places=2)

    @model_validator(mode="after")
    def reconcile(self):
        if sum((i.line_total for i in self.items), Decimal(0)) != self.subtotal:
            raise ValueError("Committed invoice subtotal differs from line totals")
        if self.subtotal - self.discount + self.tax != self.total:
            raise ValueError("Committed invoice total does not reconcile")
        if self.paid + self.due != self.total:
            raise ValueError("Committed paid and due differ from total")
        return self


class InvoiceArtifact(BaseModel):
    model_config = ConfigDict(frozen=True)
    merchant_id: str
    transaction_id: str
    storage_key: str
    sha256: str
    filename: str
    content_type: Literal["application/pdf"] = "application/pdf"


class InvoiceRepository(Protocol):
    def get_committed_sale(self, merchant_id: str, transaction_id: str) -> CommittedSale: ...
    def associate_invoice(self, merchant_id: str, transaction_id: str,
                          artifact: InvoiceArtifact) -> InvoiceArtifact:
        """Atomically attach once to a COMMITTED sale; return existing artifact on retry."""
        ...


class ArtifactStore(Protocol):
    def put_if_absent(self, key: str, content: bytes) -> None: ...


class LocalArtifactStore:
    """Atomic, immutable local storage for development or a shared durable volume.

    Production deployments should inject a durable object-store implementation.
    This is storage only; it does not implement ledger or database behavior.
    """
    def __init__(self, root: str | Path):
        self.root = Path(root)

    def put_if_absent(self, key: str, content: bytes) -> None:
        if not re.fullmatch(r"[a-f0-9]{64}/[a-f0-9]{64}\.pdf", key):
            raise ValueError("Invalid artifact key")
        target = self.root / key
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = None
        try:
            with NamedTemporaryFile(dir=target.parent, delete=False) as stream:
                temp = Path(stream.name)
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temp, target)  # Atomic publish; readers never see partial PDFs.
            except FileExistsError:
                if target.read_bytes() != content:
                    raise ValueError("Existing artifact content differs")
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)


_PDF_FONTS = ("NotoSans", "NotoSansDevanagari", "NotoSansTelugu", "NotoSansTamil")


@lru_cache(maxsize=1)
def _register_pdf_fonts():
    for name in _PDF_FONTS:
        pdfmetrics.registerFont(
            TTFont(name, Path(__file__).with_name("fonts") / f"{name}-Regular.ttf")
        )


def _document_styles():
    _register_pdf_fonts()
    styles = getSampleStyleSheet()
    for name in ("Title", "Heading2", "Heading3"):
        styles[name].fontName = _PDF_FONTS[0]
        styles[name].shaping = True
    styles.add(ParagraphStyle(name="Cell", fontName=_PDF_FONTS[0], fontSize=9,
                              leading=14, splitLongWords=True, shaping=True))
    styles.add(ParagraphStyle(name="Right", parent=styles["Cell"], alignment=TA_RIGHT))
    return styles


class _DocumentParagraph(Paragraph):
    actual_text = None

    def split(self, availWidth, availHeight):
        parts = super().split(availWidth, availHeight)
        if self.actual_text is not None and len(parts) > 1:
            parts[0].actual_text = self.actual_text
            for continuation in parts[1:]:
                continuation.actual_text = ""
        return parts

    def draw(self):
        if self.actual_text is None:
            return super().draw()
        # HarfBuzz output can contain private glyph codes. Preserve the source for PDF search and copy.
        unicode_hex = self.actual_text.encode("utf-16-be").hex()
        self.canv.addLiteral(f"/Span << /ActualText <FEFF{unicode_hex}> >> BDC")
        super().draw()
        self.canv.addLiteral("EMC")


def _paragraph(value, style):
    text = normalize("NFC", str(value)).replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text)
    font = _PDF_FONTS[0]

    def font_for(char):
        nonlocal font
        if char in "\u200c\u200d":
            return font
        code = ord(char)
        if 0x0900 <= code <= 0x097F or 0xA8E0 <= code <= 0xA8FF:
            font = "NotoSansDevanagari"
        elif 0x0C00 <= code <= 0x0C7F:
            font = "NotoSansTelugu"
        elif 0x0B80 <= code <= 0x0BFF:
            font = "NotoSansTamil"
        else:
            font = "NotoSans"
        return font

    runs = []
    has_indic_text = False
    for name, chars in groupby(text, font_for):
        content = escape("".join(chars)).replace("\n", "<br/>")
        has_indic_text |= name != _PDF_FONTS[0]
        runs.append(content if name == _PDF_FONTS[0] else f'<font name="{name}">{content}</font>')
    paragraph = _DocumentParagraph("".join(runs), style)
    if has_indic_text:
        paragraph.actual_text = text
    return paragraph


def render_invoice(sale: CommittedSale) -> bytes:
    """Render an already verified database read model. Never label it GST compliant."""
    styles = _document_styles()
    def p(value, style="Cell"):
        return _paragraph(value, styles[style])
    def money(value):
        return f"{sale.currency} {value:,.2f}"
    story = [p("BASIC INVOICE", "Title"),
             p("Not a GST tax invoice. No GST compliance certification."), Spacer(1, 16),
             p(f"Invoice: {sale.invoice_number}", "Heading2"),
             p(f"Date: {sale.invoice_date.isoformat()} | Currency: {sale.currency}"),
             p(f"Committed transaction: {sale.transaction_id}"), Spacer(1, 14),
             p("Merchant", "Heading3"), p(sale.merchant_name), p(sale.merchant_address),
             p("Bill to", "Heading3"), p(sale.buyer_name), p(sale.buyer_address), Spacer(1, 16)]
    rows = [[p(x) for x in ("Item / description", "Quantity", "Unit price", "Discount", "Amount")]]
    for item in sale.items:
        rows.append([p(item.name), p(f"{item.quantity} {item.unit}"),
                     p(money(item.unit_price), "Right"),
                     p(money(item.discount), "Right"),
                     p(money(item.line_total), "Right")])
    table = Table(rows, colWidths=[185, 60, 84, 75, 95], repeatRows=1, splitInRow=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e5edf4")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LINEBELOW", (0, 0), (-1, 0), .6, colors.HexColor("#8296aa")),
        ("LINEBELOW", (0, 1), (-1, -1), .3, colors.HexColor("#dce3ea")),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8)]))
    story.extend([table, Spacer(1, 16)])
    totals = [("Subtotal", sale.subtotal), ("Invoice discount", sale.discount),
              ("Tax (as recorded)", sale.tax), ("Total", sale.total),
              ("Paid", sale.paid), ("Amount due", sale.due)]
    summary = Table([[p(label), p(money(amount), "Right")] for label, amount in totals],
                    colWidths=[350, 149])
    summary.setStyle(TableStyle([("BACKGROUND", (0, 3), (-1, -1), colors.HexColor("#f0f4f8")),
                                ("TOPPADDING", (0, 0), (-1, -1), 6),
                                ("BOTTOMPADDING", (0, 0), (-1, -1), 6)]))
    story.append(KeepTogether(summary))
    output = BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4, leftMargin=48, rightMargin=48,
                            topMargin=42, bottomMargin=48, title="Basic invoice", author="Clandexis", invariant=1)
    def footer(canvas, document):
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(colors.HexColor("#52667a"))
        canvas.drawString(48, 26, "Clandexis | Basic invoice from a committed sale")
        canvas.drawRightString(A4[0] - 48, 26, f"Page {document.page}")
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return output.getvalue()


def generate_transaction_pdf(merchant_id: str, txn_id: str) -> tuple[bytes, str]:
    """Render the immutable invoice snapshot of a committed sale."""
    from app.services.persistence import invoice_repository

    sale = invoice_repository().get_committed_sale(str(merchant_id), str(txn_id))
    return render_invoice(sale), f"invoice-{str(txn_id)[:8]}.pdf"


class InvoiceService:
    def __init__(self, repository: InvoiceRepository, artifacts: ArtifactStore):
        self.repository = repository
        self.artifacts = artifacts

    def generate_document(self, authenticated_merchant: AuthenticatedMerchant,
                          transaction_id: str) -> InvoiceArtifact:
        if not isinstance(authenticated_merchant, AuthenticatedMerchant) or not authenticated_merchant.merchant_id:
            raise ValueError("Authenticated merchant required")
        merchant_id = authenticated_merchant.merchant_id
        sale = self.repository.get_committed_sale(merchant_id, transaction_id)
        # Revalidate even if a custom repository used model_construct or an unsafe cache.
        sale = CommittedSale.model_validate(sale.model_dump())
        if sale.merchant_id != merchant_id or sale.transaction_id != transaction_id:
            raise ValueError("Committed sale unavailable for this merchant")
        content = render_invoice(sale)
        digest = sha256(content).hexdigest()
        association = sha256(f"{merchant_id}\0{transaction_id}".encode()).hexdigest()
        key = f"{association}/{digest}.pdf"
        self.artifacts.put_if_absent(key, content)
        artifact = InvoiceArtifact(merchant_id=merchant_id, transaction_id=transaction_id,
                                   storage_key=key, sha256=digest,
                                   filename=f"invoice-{association[:16]}.pdf")
        # Separate from sale posting: failure here can only require a document retry.
        attached = self.repository.associate_invoice(merchant_id, transaction_id, artifact)
        if attached.merchant_id != merchant_id or attached.transaction_id != transaction_id:
            raise ValueError("Invalid invoice association returned by repository")
        return attached
