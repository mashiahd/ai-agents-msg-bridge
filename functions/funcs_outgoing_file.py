"""Files that agents may send: a short list of types, and the content must be what the name says."""

import base64
import binascii
import unicodedata

from models.delivery import OutgoingFile
from models.events import MessageType

MAX_FILE_BYTES = 4 * 1024 * 1024  # as base64 in JSON it must pass the 6 MB of our Nginx file
MAX_NAME, MAX_CAPTION = 100, 1024
_ZIP, _MP4 = (0, b"PK\x03\x04"), (4, b"ftyp")
# extension: kind, mimetype, and how the content starts (offset, bytes)
TYPES: dict[str, tuple[MessageType, str, tuple[tuple[int, bytes], ...]]] = {
    "jpg": (MessageType.IMAGE, "image/jpeg", ((0, b"\xff\xd8\xff"),)),
    "jpeg": (MessageType.IMAGE, "image/jpeg", ((0, b"\xff\xd8\xff"),)),
    "png": (MessageType.IMAGE, "image/png", ((0, b"\x89PNG\r\n\x1a\n"),)),
    "mp4": (MessageType.VIDEO, "video/mp4", (_MP4,)),
    "mp3": (MessageType.AUDIO, "audio/mpeg", ((0, b"ID3"), (0, b"\xff\xfb"), (0, b"\xff\xf3"), (0, b"\xff\xf2"))),
    "ogg": (MessageType.AUDIO, "audio/ogg", ((0, b"OggS"),)),
    "m4a": (MessageType.AUDIO, "audio/mp4", (_MP4,)),
    "pdf": (MessageType.DOCUMENT, "application/pdf", ((0, b"%PDF-"),)),
    "docx": (MessageType.DOCUMENT, "application/vnd.openxmlformats-officedocument.wordprocessingml.document", (_ZIP,)),
    "xlsx": (MessageType.DOCUMENT, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", (_ZIP,)),
    "pptx": (MessageType.DOCUMENT, "application/vnd.openxmlformats-officedocument.presentationml.presentation", (_ZIP,)),
    "txt": (MessageType.DOCUMENT, "text/plain", ()),
    "csv": (MessageType.DOCUMENT, "text/csv", ()),
}


class BadFile(ValueError):
    """The file cannot be sent. The text tells the agent why, and never quotes what it sent."""


def read_file(name: str, data: str, caption: str | None) -> OutgoingFile:
    """Check a file that an agent wants to send."""
    extension = name.rpartition(".")[2].lower()
    if extension not in TYPES:
        raise BadFile(f"file_name must end in one of: {', '.join(TYPES)}.")
    odd = any(unicodedata.category(char)[0] == "C" or char in '/\\:"<>|?*' for char in name)
    if odd or not 1 < len(name) - len(extension) or len(name) > MAX_NAME or name != name.strip():
        raise BadFile(f"file_name is a plain name of up to {MAX_NAME} characters, without a path.")
    kind, mimetype, starts = TYPES[extension]
    try:
        content = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise BadFile("data must be the file in plain base64, without a prefix.") from None
    if not content or len(content) > MAX_FILE_BYTES:
        raise BadFile(f"The file can have 1 byte to {MAX_FILE_BYTES // 1024**2} MB.")
    if not (any(content[offset:].startswith(start) for offset, start in starts) if starts else _is_text(content)):
        raise BadFile(f"The content is not a .{extension} file.")
    caption = (caption or "").strip() or None
    if caption and kind is MessageType.AUDIO:
        raise BadFile("An audio file has no caption. Send the text as a message of its own.")
    if caption and (len(caption) > MAX_CAPTION or any(unicodedata.category(char) in ("Cc", "Cs") and char not in "\n\r\t" for char in caption)):
        raise BadFile(f"caption can have at most {MAX_CAPTION} plain characters.")
    return OutgoingFile(name, content, kind, mimetype, caption)


def _is_text(content: bytes) -> bool:
    """Say whether this is readable text."""
    try:
        return "\0" not in content.decode("utf-8")
    except UnicodeDecodeError:
        return False
