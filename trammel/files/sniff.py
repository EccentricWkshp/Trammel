"""File type from the bytes, not the client's claim (FR-DOC-5).

Binary formats are recognized by signature. Text formats (DXF, SVG, LightBurn,
G-code, STEP) by their content; the filename extension only breaks ties between
formats the bytes can't tell apart: G-code versus plain text, an Illustrator
file versus the PDF it's saved as, a zip that is a CorelDRAW or Fusion 360 file.

`kind` is what the file is, in a word (shown on its card when it has no
preview); `mime` is what it's served as.
"""

from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass


@dataclass(frozen=True)
class Detected:
    mime: str
    #: image, pdf, illustrator, svg, eps, postscript, dxf, dwg, lightburn, stl,
    #: 3mf, step, iges, obj, gcode, hpgl, coreldraw, sketchup, fusion360,
    #: document, spreadsheet, presentation, ebook, email, calendar, contact,
    #: video, audio, font, html, json, xml, archive, program, text, other
    kind: str


#: Raster images a browser shows by itself; the others open as their preview.
BROWSER_IMAGES = frozenset(
    {
        "image/jpeg",
        "image/png",
        "image/gif",
        "image/webp",
        "image/avif",
        "image/bmp",
        "image/x-icon",
    }
)

#: Brands of an ISO media file (bytes 8-12), other than plain video.
_FTYP = {
    b"heic": ("image/heic", "image"),
    b"heix": ("image/heic", "image"),
    b"mif1": ("image/heic", "image"),
    b"msf1": ("image/heic", "image"),
    b"avif": ("image/avif", "image"),
    b"avis": ("image/avif", "image"),
    b"qt  ": ("video/quicktime", "video"),
    b"M4A ": ("audio/mp4", "audio"),
    b"M4B ": ("audio/mp4", "audio"),
    b"M4V ": ("video/x-m4v", "video"),
}

#: Signatures at the start of a file, longest first where they share a prefix.
_SIGNATURES = (
    (b"\xff\xd8\xff", "image/jpeg", "image"),
    (b"\x89PNG\r\n\x1a\n", "image/png", "image"),
    (b"GIF87a", "image/gif", "image"),
    (b"GIF89a", "image/gif", "image"),
    (b"II*\x00", "image/tiff", "image"),
    (b"MM\x00*", "image/tiff", "image"),
    (b"8BPS", "image/vnd.adobe.photoshop", "image"),
    (b"AutoCAD Binary DXF", "image/vnd.dxf", "dxf"),
    (b"\xc5\xd0\xd3\xc6", "application/postscript", "eps"),
    (
        b"\xff\xfe\xff\x0eS\x00k\x00e\x00t\x00c\x00h\x00U\x00p\x00",
        "application/vnd.sketchup.skp",
        "sketchup",
    ),
    (b"7z\xbc\xaf\x27\x1c", "application/x-7z-compressed", "archive"),
    (b"Rar!\x1a\x07", "application/vnd.rar", "archive"),
    (b"\xfd7zXZ\x00", "application/x-xz", "archive"),
    (b"\x28\xb5\x2f\xfd", "application/zstd", "archive"),
    (b"\x1f\x8b\x08", "application/gzip", "archive"),
    (b"\x1a\x45\xdf\xa3", "video/x-matroska", "video"),
    (b"fLaC", "audio/flac", "audio"),
    (b"ID3", "audio/mpeg", "audio"),
    (b"MThd", "audio/midi", "audio"),
    (b"OTTO", "font/otf", "font"),
    (b"wOFF", "font/woff", "font"),
    (b"wOF2", "font/woff2", "font"),
    (b"ttcf", "font/collection", "font"),
    (b"\x7fELF", "application/x-executable", "program"),
    (b"{\\rtf", "application/rtf", "document"),
)

#: A zip's `mimetype` member (OpenDocument, EPUB) says what it is.
_ZIP_MIMETYPES = {
    "application/vnd.oasis.opendocument.text": "document",
    "application/vnd.oasis.opendocument.spreadsheet": "spreadsheet",
    "application/vnd.oasis.opendocument.presentation": "presentation",
    "application/vnd.oasis.opendocument.graphics": "document",
    "application/epub+zip": "ebook",
}

#: Office Open XML: the member that makes a zip a Word, Excel or PowerPoint file.
_OOXML = (
    (
        "word/document.xml",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "document",
    ),
    (
        "xl/workbook.xml",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "spreadsheet",
    ),
    ("xl/workbook.bin", "application/vnd.ms-excel.sheet.binary.macroenabled.12", "spreadsheet"),
    (
        "ppt/presentation.xml",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "presentation",
    ),
)

#: Zips that are something else, known by the extension.
_ZIP_EXTENSIONS = {
    "cdr": ("application/x-cdr", "coreldraw"),
    "f3d": ("application/x-fusion360", "fusion360"),
    "f3z": ("application/x-fusion360", "fusion360"),
    "numbers": ("application/x-iwork-numbers-sffnumbers", "spreadsheet"),
    "pages": ("application/x-iwork-pages-sffpages", "document"),
    "key": ("application/x-iwork-keynote-sffkey", "presentation"),
}

#: Microsoft's older formats (compound files): a stream's name says which,
#: else the extension.
_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_OLE_STREAMS = (
    ("WordDocument", "application/msword", "document"),
    ("Workbook", "application/vnd.ms-excel", "spreadsheet"),
    ("Book", "application/vnd.ms-excel", "spreadsheet"),
    ("PowerPoint Document", "application/vnd.ms-powerpoint", "presentation"),
    ("__substg1.0_", "application/vnd.ms-outlook", "email"),
)
_OLE_EXTENSIONS = {
    "doc": ("application/msword", "document"),
    "dot": ("application/msword", "document"),
    "xls": ("application/vnd.ms-excel", "spreadsheet"),
    "ppt": ("application/vnd.ms-powerpoint", "presentation"),
    "msg": ("application/vnd.ms-outlook", "email"),
}

#: Text formats with no telling content, known by the extension.
_TEXT_EXTENSIONS = {
    "csv": ("text/csv", "spreadsheet"),
    "tsv": ("text/tab-separated-values", "spreadsheet"),
    "json": ("application/json", "json"),
    "xcs": ("application/json", "json"),
    "plt": ("application/vnd.hp-hpgl", "hpgl"),
    "hpgl": ("application/vnd.hp-hpgl", "hpgl"),
    "hpg": ("application/vnd.hp-hpgl", "hpgl"),
    "obj": ("model/obj", "obj"),
    "igs": ("model/iges", "iges"),
    "iges": ("model/iges", "iges"),
    "eml": ("message/rfc822", "email"),
    "md": ("text/markdown", "text"),
}

_MAIL_HEADERS = ("received:", "return-path:", "delivered-to:", "mime-version:", "from:")


def detect(head: bytes, name: str = "", size: int | None = None, path=None) -> Detected:
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    found = _binary(head, ext, size, path)
    if found is not None:
        return found

    text = _as_text(head)
    if text is None:
        return Detected("application/octet-stream", "other")
    return _text(text, ext)


def _binary(head: bytes, ext: str, size: int | None, path) -> Detected | None:
    for signature, mime, kind in _SIGNATURES:
        if head.startswith(signature):
            if kind == "video" and b"webm" in head[:64]:
                return Detected("video/webm", "video")
            return Detected(mime, kind)
    if head.startswith(b"%PDF-"):
        if ext == "ai":
            return Detected("application/pdf", "illustrator")
        return Detected("application/pdf", "pdf")
    if head[4:8] == b"ftyp":
        mime, kind = _FTYP.get(head[8:12], ("video/mp4", "video"))
        return Detected(mime, kind)
    if head[:4] == b"RIFF":
        form = head[8:12]
        if form == b"WEBP":
            return Detected("image/webp", "image")
        if form == b"AVI ":
            return Detected("video/x-msvideo", "video")
        if form == b"WAVE":
            return Detected("audio/wav", "audio")
        if form[:3].upper() == b"CDR":
            return Detected("application/x-cdr", "coreldraw")
    if head.startswith(b"OggS"):
        if b"theora" in head[:128]:
            return Detected("video/ogg", "video")
        return Detected("audio/ogg", "audio")
    if head.startswith(b"PK\x03\x04"):
        return _zip(path, ext)
    if head.startswith(_OLE):
        return _ole(head, ext, path)
    if head[:3] == b"AC1" and head[3:6].isdigit():
        return Detected("image/vnd.dwg", "dwg")
    if len(head) >= 262 and head[257:262] == b"ustar":
        return Detected("application/x-tar", "archive")
    if size is not None and size >= 84 and not head[:5].lower().startswith(b"solid"):
        count = int.from_bytes(head[80:84], "little") if len(head) >= 84 else -1
        if count >= 0 and 84 + count * 50 == size:
            return Detected("model/stl", "stl")

    # Short signatures, checked after a binary STL (whose 80-byte header can
    # start with anything) and each with something more to confirm it.
    if head[:2] == b"BM" and len(head) >= 18:
        declared = int.from_bytes(head[2:6], "little")
        header = int.from_bytes(head[14:18], "little")
        if header in (12, 40, 52, 56, 64, 108, 124) and (size is None or declared == size):
            return Detected("image/bmp", "image")
    if head[:4] == b"\x00\x00\x01\x00" and ext in ("ico", "cur"):
        return Detected("image/x-icon", "image")
    if head[:4] == b"\x00\x01\x00\x00" and ext in ("ttf", "ttc", "otf"):
        return Detected("font/ttf", "font")
    if head[:2] == b"MZ" and len(head) >= 64:
        offset = int.from_bytes(head[60:64], "little")
        if head[offset : offset + 4] == b"PE\x00\x00":
            return Detected("application/vnd.microsoft.portable-executable", "program")
    if len(head) >= 2 and head[0] == 0xFF and head[1] & 0xF0 == 0xF0:
        if ext == "aac":
            return Detected("audio/aac", "audio")
        if ext in ("mp3", "mp2", "mpga"):
            return Detected("audio/mpeg", "audio")
    return None


def _zip(path, ext: str) -> Detected:
    names, mimetype = _zip_contents(path)
    if "3D/3dmodel.model" in names:
        return Detected("model/3mf", "3mf")
    if mimetype in _ZIP_MIMETYPES:
        return Detected(mimetype, _ZIP_MIMETYPES[mimetype])
    for member, mime, kind in _OOXML:
        if member in names:
            return Detected(mime, kind)
    if ext in _ZIP_EXTENSIONS:
        return Detected(*_ZIP_EXTENSIONS[ext])
    return Detected("application/zip", "archive")


def _zip_contents(path) -> tuple[frozenset[str], str]:
    """A zip's member names, and its `mimetype` member's text when it has one."""
    if path is None or not _small_directory(path):
        return frozenset(), ""
    try:
        with zipfile.ZipFile(path) as zf:
            names = frozenset(zf.namelist())
            mimetype = ""
            if "mimetype" in names and zf.getinfo("mimetype").file_size <= 200:
                mimetype = zf.read("mimetype").decode("ascii", "replace").strip()
            return names, mimetype
    except zipfile.BadZipFile, OSError, KeyError:
        return frozenset(), ""


#: The largest zip directory looked into. Python's zipfile reads all of it, each
#: entry taking ~600 bytes of memory for 46 or more on disk, so a 100 MB upload
#: of empty entries would cost the web worker ~700 MB. A Word or Excel file's,
#: a 3MF's or a Fusion 360 file's is a few KB; a zip with a larger one is
#: an archive, and isn't opened (0.12.5).
MAX_ZIP_DIRECTORY = 1024 * 1024
_ZIP_END = b"PK\x05\x06"


def _small_directory(path) -> bool:
    """Whether the zip's central directory, by its end record, is small enough
    to read. ZIP64 (an end record of 0xFFFFFFFF) is never small enough."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, io.SEEK_END)
            size = fh.tell()
            back = min(size, 22 + 0xFFFF)  # the end record, and a comment of up to 64 KB
            fh.seek(size - back)
            tail = fh.read(back)
    except OSError, TypeError:
        return False
    at = tail.rfind(_ZIP_END)
    if at < 0 or len(tail) < at + 22:
        return False
    return int.from_bytes(tail[at + 12 : at + 16], "little") <= MAX_ZIP_DIRECTORY


def _ole(head: bytes, ext: str, path) -> Detected:
    sample = head
    if path is not None:
        try:
            with open(path, "rb") as fh:
                sample = fh.read(1024 * 1024)
        except OSError:
            pass
    for stream, mime, kind in _OLE_STREAMS:
        if stream.encode("utf-16-le") in sample:
            return Detected(mime, kind)
    if ext in _OLE_EXTENSIONS:
        return Detected(*_OLE_EXTENSIONS[ext])
    return Detected("application/x-ole-storage", "other")


def _text(text: str, ext: str) -> Detected:
    stripped = text.lstrip("\ufeff \t\r\n")
    lower = stripped[:2000].lower()
    if "<lightburnproject" in lower:
        return Detected("application/x-lightburn", "lightburn")
    if "<svg" in lower and (
        lower.startswith("<?xml")
        or lower.startswith("<svg")
        or lower.startswith("<!--")
        or lower.startswith("<!doctype svg")
    ):
        return Detected("image/svg+xml", "svg")
    if lower.startswith("solid") and "facet" in lower:
        return Detected("model/stl", "stl")
    first = [line.strip() for line in stripped.splitlines()[:4]]
    if len(first) >= 2 and first[0] == "0" and first[1] in ("SECTION", "section"):
        return Detected("image/vnd.dxf", "dxf")
    if stripped.startswith("ISO-10303-21"):
        return Detected("model/step", "step")
    if stripped.startswith("%!PS"):
        # Illustrator's own files before CS were PostScript; an EPS saved from
        # Illustrator is still an EPS.
        if ext == "ai":
            return Detected("application/postscript", "illustrator")
        if "epsf" in lower.split("\n", 1)[0]:
            return Detected("application/postscript", "eps")
        if "%%creator: adobe illustrator" in lower:
            return Detected("application/postscript", "illustrator")
        return Detected("application/postscript", "postscript")
    if lower.startswith("begin:vcalendar"):
        return Detected("text/calendar", "calendar")
    if lower.startswith("begin:vcard"):
        return Detected("text/vcard", "contact")
    if lower.startswith("<!doctype html") or lower.startswith("<html"):
        return Detected("text/html", "html")
    if lower.startswith("<?xml"):
        return Detected("application/xml", "xml")
    if ext in _TEXT_EXTENSIONS:
        return Detected(*_TEXT_EXTENSIONS[ext])
    if lower.startswith(_MAIL_HEADERS) and "\nsubject:" in lower:
        return Detected("message/rfc822", "email")
    if ext in ("gcode", "gco", "nc", "ngc", "tap") or _looks_like_gcode(stripped):
        return Detected("text/x-gcode", "gcode")
    # IGES: 80-column records, the section letter in column 73.
    raw = stripped.split("\n", 1)[0].rstrip("\r")
    if len(raw) >= 74 and raw[72] == "S" and raw[73:80].strip() == "1":
        return Detected("model/iges", "iges")
    return Detected("text/plain", "text")


def _as_text(head: bytes) -> str | None:
    if b"\x00" in head[:4096]:
        return None
    try:
        return head.decode("utf-8")
    except UnicodeDecodeError as exc:
        # A multi-byte character cut off by the sample boundary is still text.
        if exc.start > len(head) - 4:
            return head[: exc.start].decode("utf-8")
        try:
            return head.decode("latin-1")
        except UnicodeDecodeError:  # pragma: no cover - latin-1 decodes anything
            return None


def _looks_like_gcode(text: str) -> bool:
    lines = [line.strip() for line in text.splitlines()[:40] if line.strip()]
    commands = [line for line in lines if line[:1] in ("G", "M") and line[1:2].isdigit()]
    return len(lines) >= 3 and len(commands) >= len(lines) // 2


def strip_jpeg_gps(data: bytes) -> bytes:
    """Remove GPS tags from a JPEG's EXIF segment without re-encoding the image.

    The pixels and every other segment are kept byte-for-byte; only the APP1
    EXIF segment is replaced. Returns `data` unchanged when there is no GPS.
    """
    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as img:
            exif = img.getexif()
    except Exception:  # noqa: BLE001 — an unreadable image is stored as-is
        return data
    gps_tag = 0x8825
    if gps_tag not in exif:
        return data
    del exif[gps_tag]
    new_payload = b"Exif\x00\x00" + exif.tobytes()

    out = bytearray(data[:2])  # SOI
    i = 2
    replaced = False
    while i + 4 <= len(data) and data[i] == 0xFF:
        marker = data[i + 1]
        if marker == 0xDA:  # start of scan: the rest is image data
            break
        length = int.from_bytes(data[i + 2 : i + 4], "big")
        segment = data[i : i + 2 + length]
        if not replaced and marker == 0xE1 and segment[4:10] == b"Exif\x00\x00":
            out += b"\xff\xe1" + (len(new_payload) + 2).to_bytes(2, "big") + new_payload
            replaced = True
        else:
            out += segment
        i += 2 + length
    out += data[i:]
    return bytes(out) if replaced else data
