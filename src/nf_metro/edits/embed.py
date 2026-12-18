"""Hand edits stored in the map source, as one ``%%metro edits:`` line.

The line's payload is the JSON ``{"nf_metro_version": ..., "edits": [...]}``,
either encoded (``v<VERSION>.`` followed by the gzipped JSON in unpadded
base64url, the default) or raw on one line with a ``"version"`` key.  It is
written by tools, never by hand, so it only has to be safe on one line.
"""

from __future__ import annotations

import base64
import binascii
import gzip
import json
import re
import zlib
from collections.abc import Iterable

from nf_metro.edits.model import (
    VERSION,
    Edit,
    EditsDocument,
    EditsFormatError,
    check_version,
    edits_from_json_list,
    edits_to_json_list,
)

DIRECTIVE = "edits"

# Equal to the playground's MAX_LINK_BYTES, so a crafted payload cannot make a
# render decompress gigabytes.
MAX_DECODED_BYTES = 4 * 1024 * 1024

_ENCODED_VERSION = f"v{VERSION}"
_LINE = re.compile(rf"^[ \t]*%%metro[ \t]+{DIRECTIVE}:[^\n]*(?:\n|$)", re.MULTILINE)


def encode_edits(
    edits: Iterable[Edit], nf_metro_version: str, *, raw: bool = False
) -> str:
    """Return the ``%%metro edits:`` payload for *edits*, encoded unless *raw*."""
    data: dict[str, object] = {
        "nf_metro_version": nf_metro_version,
        "edits": edits_to_json_list(edits),
    }
    if raw:
        return json.dumps({"version": VERSION, **data}, separators=(",", ":"))
    text = json.dumps(data, separators=(",", ":")).encode("utf-8")
    packed = base64.urlsafe_b64encode(gzip.compress(text, mtime=0))
    return f"{_ENCODED_VERSION}.{packed.decode('ascii').rstrip('=')}"


def decode_edits(payload: str) -> EditsDocument:
    """Read an ``%%metro edits:`` payload, raising :class:`EditsFormatError`.

    The document carries the edits and the nf-metro version that wrote them,
    but no source.
    """
    payload = payload.strip()
    data = _raw_data(payload) if payload.startswith("{") else _encoded_data(payload)
    if not isinstance(data, dict) or not isinstance(data.get("edits"), list):
        raise EditsFormatError("the edits data is not a changeset")
    return EditsDocument(
        source="",
        nf_metro_version=str(data.get("nf_metro_version") or ""),
        edits=edits_from_json_list(data["edits"]),
    )


def _raw_data(payload: str) -> object:
    try:
        data = json.loads(payload)
    except ValueError as e:
        raise EditsFormatError(f"the edits JSON is unreadable ({e})") from None
    check_version(data.get("version") if isinstance(data, dict) else None)
    return data


def _encoded_data(payload: str) -> object:
    version, dot, body = payload.partition(".")
    if not dot:
        raise EditsFormatError("expected 'v<version>.<data>'")
    if version != _ENCODED_VERSION:
        check_version(version.removeprefix("v"))
    inflater = zlib.decompressobj(wbits=31)
    try:
        packed = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
        text = inflater.decompress(packed, MAX_DECODED_BYTES)
    except (binascii.Error, zlib.error) as e:
        raise EditsFormatError(f"the edits data is unreadable ({e})") from None
    if inflater.unconsumed_tail:
        raise EditsFormatError("the edits are too large to read")
    try:
        return json.loads(text.decode("utf-8"))
    except ValueError as e:
        raise EditsFormatError(f"the edits data is unreadable ({e})") from None


def embedded_edits_payload(source: str) -> str | None:
    """Return the payload of *source*'s last ``%%metro edits:`` line, if any."""
    lines = _LINE.findall(source)
    if not lines:
        return None
    return lines[-1].split(":", 1)[1].strip()


def strip_embedded_edits(source: str) -> str:
    """Return *source* without its ``%%metro edits:`` lines.

    Removing a line also drops the blank lines :func:`embed_edits` put before
    it, so a map saved with edits strips back to the map saved without.
    """
    stripped, removed = _LINE.subn("", source)
    return stripped.rstrip() + "\n" if removed else source


def embed_edits(
    source: str, edits: Iterable[Edit], nf_metro_version: str, *, raw: bool = False
) -> str:
    """Return *source* with *edits* as its last line, replacing any it had.

    *raw* writes the JSON as it is rather than encoded.  With no edits, the
    source comes back without an edits line.
    """
    body = strip_embedded_edits(source).rstrip() + "\n"
    edits = tuple(edits)
    if not edits:
        return body
    payload = encode_edits(edits, nf_metro_version, raw=raw)
    return f"{body}\n%%metro {DIRECTIVE}: {payload}\n"
