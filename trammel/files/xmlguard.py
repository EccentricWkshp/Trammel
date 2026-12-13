"""The guard on XML read from a stored file (LightBurn projects, 3MF parts).

None of these formats declares a DOCTYPE. One that does could define entities
for the parser to expand, so such a file isn't parsed at all. The whole
document is searched: a comment can hide where the prolog ends, so looking
only before the first tag, or in the first few kilobytes, isn't enough (0.12.5).

The search is for ASCII bytes, which holds for UTF-8 and the single-byte
encodings. A document in UTF-16 or UTF-32 (a byte-order mark, or a zero byte
at the start) is refused too: none of these formats is saved that way, and
the markup there isn't ASCII.
"""

from __future__ import annotations

import io
from typing import BinaryIO

_MARKERS = (b"<!DOCTYPE", b"<!ENTITY")
_CHUNK = 1024 * 1024


def refused(stream: BinaryIO) -> bool:
    """Whether an XML document, read from `stream` to its end, may not be parsed."""
    tail = b""
    first = True
    while chunk := stream.read(_CHUNK):
        if first:
            if chunk[:2] in (b"\xff\xfe", b"\xfe\xff") or b"\x00" in chunk[:4]:
                return True
            first = False
        window = tail + chunk
        if any(marker in window for marker in _MARKERS):
            return True
        tail = window[-(len(_MARKERS[0]) - 1) :]
    return False


def refused_bytes(data: bytes) -> bool:
    return refused(io.BytesIO(data))
