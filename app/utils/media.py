import hashlib
import mimetypes
from pathlib import Path
from typing import Optional, Tuple, Union

MIME_EXT_MAP = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".heic": "image/heic",
    ".mp3": "audio/mp3",
    ".wav": "audio/wav",
    ".m4a": "audio/m4a",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",  # WhatsApp voice notes often come as opus/ogg
    ".aac": "audio/aac",
}

def detect_mime_type_from_bytes(file_bytes: Optional[bytes]) -> Optional[str]:
    """Detect MIME type from magic-byte file signatures when filename/MIME is missing."""
    if not file_bytes:
        return None
    header = file_bytes[:64]

    # Documents
    if header.startswith(b"%PDF-"):
        return "application/pdf"

    # Images
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "image/webp"
    if header.startswith(b"BM"):
        return "image/bmp"
    if header.startswith((b"II*\x00", b"MM\x00*")):
        return "image/tiff"

    # Audio
    if header.startswith(b"OggS"):
        return "audio/ogg"
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WAVE":
        return "audio/wav"
    if header.startswith(b"fLaC"):
        return "audio/flac"
    if header.startswith(b"#!AMR"):
        return "audio/amr"
    if header.startswith(b"ID3"):
        return "audio/mp3"
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        return "audio/webm"
    if len(header) >= 2 and header[0] == 0xFF and (header[1] & 0xF6) == 0xF0:
        return "audio/aac"
    if len(header) >= 2 and header[0] == 0xFF and (header[1] & 0xE0) == 0xE0:
        return "audio/mp3"

    # ISO Base Media File Format (HEIC, M4A, MP4)
    if len(header) >= 12 and header[4:8] == b"ftyp":
        brand = header[8:12]
        if brand in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"):
            return "image/heic"
        if brand in (b"M4A ", b"M4B ", b"mp42", b"isom"):
            return "audio/m4a"

    return None


def detect_mime_type(
    file_path: Optional[Union[str, Path]] = None,
    file_bytes: Optional[bytes] = None,
) -> str:
    if file_path is not None:
        path = Path(file_path)
        suffix = path.suffix.lower()
        if suffix in MIME_EXT_MAP:
            return MIME_EXT_MAP[suffix]
        guessed, _ = mimetypes.guess_type(str(path))
        if guessed and guessed != "application/octet-stream":
            return guessed
        if file_bytes is None and path.is_file():
            with path.open("rb") as fh:
                file_bytes = fh.read(64)

    detected = detect_mime_type_from_bytes(file_bytes)
    if detected:
        return detected
    return "application/octet-stream"

def compute_payload_fingerprint(
    merchant_id: str,
    raw_text: Optional[str] = None,
    media_bytes: Optional[bytes] = None,
    message_id: Optional[str] = None,
) -> str:
    """
    Generate an idempotency key/fingerprint to identify duplicate requests.
    If message_id is provided from WhatsApp, uses that alongside merchant_id;
    otherwise computes SHA-256 hash of the content payload.
    """
    hasher = hashlib.sha256()
    hasher.update(merchant_id.encode("utf-8"))

    if message_id:
        hasher.update(f":msg:{message_id}".encode("utf-8"))
    else:
        if raw_text:
            hasher.update(f":text:{raw_text.strip()}".encode("utf-8"))
        if media_bytes:
            hasher.update(b":media:" + hashlib.md5(media_bytes).digest())

    return hasher.hexdigest()
