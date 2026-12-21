from __future__ import annotations

from typing import Any

_MAX_MOJIBAKE_LAYERS = 4


def _encode_single_byte_compat(text: str) -> bytes | None:
    """Encode text using the byte values a cp1252/latin-1 decoding produced.

    Mojibake often mixes Latin-1 control characters with cp1252 punctuation
    (for example ``œ``, ``Œ`` and curly quotes), so a single codec is not
    always enough to reconstruct the original UTF-8 bytes.
    """
    raw = bytearray()
    for char in text:
        try:
            raw.extend(char.encode("latin-1"))
            continue
        except UnicodeEncodeError:
            pass
        try:
            raw.extend(char.encode("cp1252"))
        except UnicodeEncodeError:
            return None
    if not any(byte >= 0x80 for byte in raw):
        return None
    return bytes(raw)


def _repair_layers(text: str) -> str:
    """Undo as many UTF-8 -> single-byte -> UTF-8 mojibake layers as possible."""
    current = text
    for _ in range(_MAX_MOJIBAKE_LAYERS):
        raw = _encode_single_byte_compat(current)
        if raw is None:
            break
        try:
            candidate = raw.decode("utf-8")
        except UnicodeDecodeError:
            break
        if candidate == current:
            break
        current = candidate
    return current


def repair_mojibake(value: str) -> str:
    """Best-effort repair of common UTF-8 mojibake while leaving normal text intact."""
    if not isinstance(value, str) or not value:
        return value

    repaired = _repair_layers(value)
    if repaired != value:
        return repaired

    # Mixed strings (for example valid Chinese plus a garbled path segment)
    # cannot be encoded as one byte string, so repair each single-byte run.
    pieces: list[str] = []
    run: list[str] = []
    for char in value:
        if _encode_single_byte_compat(char) is not None or ord(char) < 0x80:
            run.append(char)
            continue
        if run:
            piece = "".join(run)
            pieces.append(_repair_layers(piece))
            run = []
        pieces.append(char)
    if run:
        pieces.append(_repair_layers("".join(run)))
    return "".join(pieces)


def repair_mojibake_tree(value: Any) -> Any:
    """Recursively repair strings in decoded JSON-like data."""
    if isinstance(value, str):
        return repair_mojibake(value)
    if isinstance(value, list):
        return [repair_mojibake_tree(item) for item in value]
    if isinstance(value, tuple):
        return tuple(repair_mojibake_tree(item) for item in value)
    if isinstance(value, dict):
        return {
            repair_mojibake(key) if isinstance(key, str) else key: repair_mojibake_tree(item)
            for key, item in value.items()
        }
    return value
