"""Bounded, keyed projections of Douyin ``message/send`` request protobufs.

This module is diagnostic only.  It never returns request text, tokens, tickets,
identifiers, header values, or raw protobuf bytes.  Stable correlations require
an operator-provisioned HMAC key; without one only presence/shape is exposed.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re

from core.im_receipt import _Malformed, _fields, _message, _varint_field, _bytes_field

SEND_CMD = 100
_SEND_BODY_FIELD = 100
MAX_REQUEST_BYTES = 64 * 1024
MAX_TEXT_BYTES = 16 * 1024
_MAX_FIELDS = 64
_CLIENT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*\Z")
_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-5][0-9a-fA-F]{3}-"
    r"[89aAbB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}\Z"
)
# Header values are deliberately excluded.  These booleans are enough to compare
# the official page path without persisting identity material.
_HEADER_FLAGS = (
    "identity_security_token",
    "identity_security_device_id",
    "identity_security_aid",
    "aid_new",
    "app_name",
)
_IDENTITY_HEADER_NAMES = frozenset(_HEADER_FLAGS[:3])
_IDENTITY_AID = b"2906"


def _alias(key, domain, value):
    if key is None or value in (None, b"", ""):
        return None
    if isinstance(value, str):
        value = value.encode("utf-8")
    return hmac.new(key, domain.encode("ascii") + b":" + bytes(value), hashlib.sha256).hexdigest()[:24]


def _strict_text(value, *, limit=MAX_TEXT_BYTES):
    if value is None or len(value) > limit:
        raise _Malformed("text field too large")
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _Malformed("text field is not UTF-8") from exc


def _shape(value, *, client=False):
    if value is None:
        return "missing"
    try:
        text = value.decode("utf-8")
    except UnicodeDecodeError:
        return "binary"
    if client and _UUID_RE.fullmatch(text):
        return "uuid"
    if text.isdecimal():
        return "decimal"
    if client and _CLIENT_ID_RE.fullmatch(text):
        return "opaque"
    return "text"


def _field_shape(data):
    fields = []
    for number, wire, value in _fields(data):
        fields.append(f"{number}:{wire}")
        if len(fields) > _MAX_FIELDS:
            raise _Malformed("too many fields")
    return fields


def _map_entries(data, field_number):
    result = []
    for number, wire, value in _fields(data):
        if number != field_number:
            continue
        if wire != 2 or len(result) >= 64:
            raise _Malformed("invalid map field")
        item = _message(bytes(value))
        key = _strict_text(_bytes_field(item, 1), limit=256)
        raw_value = _bytes_field(item, 2)
        if raw_value is None or len(raw_value) > 8192:
            raise _Malformed("invalid map value")
        result.append((key, raw_value))
    return result


def _content_projection(raw, key):
    projection = {"present": raw is not None}
    if raw is None:
        return projection
    projection["bytes"] = len(raw)
    projection["hmac"] = _alias(key, "content", raw)
    text = _strict_text(raw)
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        projection["json"] = False
        return projection
    projection["json"] = isinstance(value, dict)
    if not isinstance(value, dict):
        return projection
    projection["keys"] = sorted(str(k)[:80] for k in value.keys())[:32]
    body_text = value.get("text")
    if isinstance(body_text, str):
        projection["textBytes"] = len(body_text.encode("utf-8"))
    awe_type = value.get("aweType")
    if isinstance(awe_type, int) and not isinstance(awe_type, bool):
        projection["aweType"] = awe_type
    content_type = value.get("type")
    if isinstance(content_type, int) and not isinstance(content_type, bool):
        projection["contentType"] = content_type
    rich = value.get("richTextInfos")
    if isinstance(rich, list):
        projection["richTextCount"] = min(len(rich), 999)
    return projection


def _header_projection(outer):
    flags = {name: False for name in _HEADER_FLAGS}
    names = []
    for name, _raw in _map_entries(outer, 15):
        normalized = name.strip().lower()
        names.append(normalized[:80])
        if normalized in flags:
            flags[normalized] = True
    return {"names": sorted(set(names))[:64], "flags": flags}


def _strict_json_object(raw):
    text = _strict_text(raw, limit=8192)

    def no_duplicates(pairs):
        value = {}
        for name, item in pairs:
            if name in value:
                raise _Malformed("duplicate JSON key")
            value[name] = item
        return value

    try:
        value = json.loads(text, object_pairs_hook=no_duplicates)
    except (ValueError, TypeError, RecursionError) as exc:
        raise _Malformed("invalid JSON header") from exc
    if not isinstance(value, dict):
        raise _Malformed("identity token header is not an object")
    return value


def _read_raw_varint(data, pos):
    start = pos
    value = 0
    for index in range(10):
        if pos >= len(data):
            raise _Malformed("truncated varint")
        byte = data[pos]
        pos += 1
        if index == 9 and byte > 1:
            raise _Malformed("varint overflow")
        value |= (byte & 0x7F) << (7 * index)
        if not byte & 0x80:
            return value, pos, data[start:pos]
    raise _Malformed("varint too long")


def _raw_field_spans(data):
    """Yield raw top-level fields without normalizing their encoding."""
    pos = 0
    while pos < len(data):
        start = pos
        key, pos, _key_raw = _read_raw_varint(data, pos)
        number, wire = key >> 3, key & 7
        if number == 0:
            raise _Malformed("field 0")
        value = None
        if wire == 0:
            _value, pos, _raw = _read_raw_varint(data, pos)
        elif wire == 1:
            pos += 8
        elif wire == 2:
            length, pos, _raw = _read_raw_varint(data, pos)
            value_start = pos
            pos += length
            value = data[value_start:pos]
        elif wire == 5:
            pos += 4
        else:
            raise _Malformed("unsupported protobuf wire type")
        if pos > len(data):
            raise _Malformed("truncated protobuf field")
        yield number, wire, value, data[start:pos]


def _encode_varint(value):
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _encode_bytes_field(number, value):
    value = value.encode("utf-8") if isinstance(value, str) else bytes(value)
    return _encode_varint((number << 3) | 2) + _encode_varint(len(value)) + value


def _encode_map_entry(number, name, value):
    body = _encode_bytes_field(1, name) + _encode_bytes_field(2, value)
    return _encode_bytes_field(number, body)


def inject_identity_security_headers(raw, headers):
    """Return one send request with official identity map entries replaced.

    This is used only while a Playwright route has paused the first outgoing
    request.  It preserves every non-identity byte/field and rejects malformed
    or duplicate identity keys rather than trying to repair ambiguous input.
    """
    if not isinstance(raw, (bytes, bytearray)) or not raw or len(raw) > MAX_REQUEST_BYTES:
        raise ValueError("invalid send request")
    expected = {
        "identity_security_token": headers.get("identity_security_token"),
        "identity_security_device_id": headers.get("identity_security_device_id"),
        "identity_security_aid": headers.get("identity_security_aid"),
    }
    if any(not isinstance(value, str) or not value for value in expected.values()):
        raise ValueError("invalid identity headers")
    if expected["identity_security_aid"] != "2906":
        raise ValueError("invalid identity aid")
    output = bytearray()
    seen = set()
    for number, wire, value, raw_field in _raw_field_spans(bytes(raw)):
        if number == 15 and wire == 2:
            entry = _message(bytes(value))
            name = _strict_text(_bytes_field(entry, 1), limit=256).strip().lower()
            if name in _IDENTITY_HEADER_NAMES:
                if name in seen:
                    raise ValueError("duplicate identity header")
                seen.add(name)
                continue
        # All unrelated fields retain their original tag, length/value varints,
        # order, and payload bytes verbatim.
        output.extend(raw_field)
    for name in ("identity_security_token", "identity_security_device_id", "identity_security_aid"):
        output.extend(_encode_map_entry(15, name, expected[name]))
    if len(output) > MAX_REQUEST_BYTES:
        raise ValueError("send request too large")
    return bytes(output)


def identity_security_fingerprint(raw, key):
    """Validate and fingerprint the three official IM identity headers.

    The returned record is safe to log: it contains presence/shape and keyed
    digests only.  Raw token/device values and protobuf bytes never leave this
    function.  ``valid`` is true only for exactly one value per identity key,
    a ``{\"token\": <non-empty string>}`` token envelope, a non-empty decimal
    device id, and ``identity_security_aid == \"2906\"``.
    """
    result = {
        "valid": False,
        "reason": "unknown_request",
        "tokenHmac": None,
        "deviceHmac": None,
        "tokenShape": "missing",
        "deviceShape": "missing",
        "aidValid": False,
    }
    if key is None or not isinstance(raw, (bytes, bytearray)) or not raw or len(raw) > MAX_REQUEST_BYTES:
        return result
    try:
        outer = _message(bytes(raw), decision_fields=(1, 8))
        if _varint_field(outer, 1) != SEND_CMD:
            result["reason"] = "not_send_request"
            return result
        selected = {}
        for name, value in _map_entries(bytes(raw), 15):
            normalized = name.strip().lower()
            if normalized not in _IDENTITY_HEADER_NAMES:
                continue
            if normalized in selected:
                result["reason"] = "duplicate_identity_header"
                return result
            selected[normalized] = value
        token_raw = selected.get("identity_security_token")
        device_raw = selected.get("identity_security_device_id")
        aid_raw = selected.get("identity_security_aid")
        if token_raw is None or device_raw is None or aid_raw is None:
            result["reason"] = "missing_identity_header"
            return result
        envelope = _strict_json_object(token_raw)
        token = envelope.get("token")
        if not isinstance(token, str) or not token or len(token.encode("utf-8")) > 8192:
            result["reason"] = "invalid_identity_token"
            return result
        if set(envelope) != {"token"}:
            result["reason"] = "invalid_identity_token_shape"
            return result
        device = _strict_text(device_raw, limit=256)
        result["deviceShape"] = "decimal" if device.isdecimal() else "text"
        result["tokenShape"] = "json_token"
        if not device or not device.isdecimal():
            result["reason"] = "invalid_identity_device"
            return result
        result["aidValid"] = aid_raw == _IDENTITY_AID
        if not result["aidValid"]:
            result["reason"] = "invalid_identity_aid"
            return result
        result["tokenHmac"] = _alias(key, "identity-token", token)
        result["deviceHmac"] = _alias(key, "identity-device", device)
        result["valid"] = True
        result["reason"] = "ok"
        return result
    except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
        result["reason"] = "malformed_request"
        return result


def parse_send_request(raw, key=None):
    """Return a metadata-only request projection, or ``None`` for unknown bytes."""
    if not isinstance(raw, (bytes, bytearray)) or not raw or len(raw) > MAX_REQUEST_BYTES:
        return None
    raw = bytes(raw)
    try:
        outer = _message(raw, decision_fields=(1, 8))
        cmd = _varint_field(outer, 1)
        body_raw = _bytes_field(outer, 8)
        if cmd != SEND_CMD or body_raw is None:
            return None
        body = _message(body_raw, decision_fields=(_SEND_BODY_FIELD,))
        send_raw = _bytes_field(body, _SEND_BODY_FIELD)
        if send_raw is None:
            return None
        send = _message(send_raw, decision_fields=(1, 2, 3, 4, 6, 7, 8, 10, 11))
        conversation_id = _bytes_field(send, 1)
        conversation_type = _varint_field(send, 2)
        conversation_short_id = _varint_field(send, 3)
        content = _bytes_field(send, 4)
        message_type = _varint_field(send, 6)
        ticket = _bytes_field(send, 7)
        client_id = _bytes_field(send, 8)
        mentioned = sum(1 for number, _wire, _value in _fields(send_raw) if number == 9)
        ext = _map_entries(send_raw, 5)
        client_ext = _map_entries(send_raw, 12)
        result = {
            "schema": 1,
            "known": True,
            "requestBytes": len(raw),
            "requestHmac": _alias(key, "request", raw),
            "outerFields": _field_shape(raw),
            "bodyFields": _field_shape(body_raw),
            "sendFields": _field_shape(send_raw),
            "cmd": cmd,
            "sequencePresent": _varint_field(outer, 2) is not None,
            "inboxType": _varint_field(outer, 6),
            "configId": _varint_field(outer, 16),
            "authType": _varint_field(outer, 18),
            "sdkVersion": _strict_text(_bytes_field(outer, 3), limit=256) if _bytes_field(outer, 3) is not None else None,
            "buildNumber": _strict_text(_bytes_field(outer, 7), limit=256) if _bytes_field(outer, 7) is not None else None,
            "channel": _strict_text(_bytes_field(outer, 10), limit=256) if _bytes_field(outer, 10) is not None else None,
            "devicePlatform": _strict_text(_bytes_field(outer, 11), limit=256) if _bytes_field(outer, 11) is not None else None,
            "deviceType": _strict_text(_bytes_field(outer, 12), limit=256) if _bytes_field(outer, 12) is not None else None,
            "osVersion": _strict_text(_bytes_field(outer, 13), limit=256) if _bytes_field(outer, 13) is not None else None,
            "versionCode": _strict_text(_bytes_field(outer, 14), limit=256) if _bytes_field(outer, 14) is not None else None,
            "tokenPresent": bool(_bytes_field(outer, 4)),
            "deviceIdPresent": bool(_bytes_field(outer, 9)),
            "conversationType": conversation_type,
            "conversationIdShape": _shape(conversation_id),
            "conversationIdHmac": _alias(key, "conversation-id", conversation_id),
            "conversationShortIdPresent": conversation_short_id is not None,
            "conversationShortIdHmac": _alias(key, "conversation-short-id", str(conversation_short_id)) if conversation_short_id is not None else None,
            "ticketPresent": bool(ticket),
            "ticketBytes": len(ticket) if ticket is not None else 0,
            "ticketHmac": _alias(key, "ticket", ticket),
            "clientMessageIdShape": _shape(client_id, client=True),
            "clientMessageIdHmac": _alias(key, "client-message-id", client_id),
            "messageType": message_type,
            "mentionedUsersCount": mentioned,
            "content": _content_projection(content, key),
            "extKeys": sorted({name[:80] for name, _ in ext})[:64],
            "clientExtKeys": sorted({name[:80] for name, _ in client_ext})[:64],
            "headers": _header_projection(raw),
        }
        return result
    except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
        return None


def request_bytes(request):
    """Recover CDP request bytes without guessing that ``postData`` is base64."""
    entries = request.get("postDataEntries") if isinstance(request, dict) else None
    if isinstance(entries, list) and entries:
        chunks = []
        try:
            for entry in entries:
                value = entry.get("bytes") if isinstance(entry, dict) else None
                if not isinstance(value, str):
                    return b"", "unavailable"
                chunks.append(base64.b64decode(value, validate=True))
        except (ValueError, TypeError):
            return b"", "unavailable"
        raw = b"".join(chunks)
        return (raw, "postDataEntries") if len(raw) <= MAX_REQUEST_BYTES else (b"", "oversize")
    value = request.get("postData") if isinstance(request, dict) else None
    if not isinstance(value, str):
        return b"", "missing"
    # Chromium exposes this as a string.  Latin-1 is the only reversible mapping
    # for byte values; UTF-8 is used only when the string contains real Unicode.
    try:
        raw = value.encode("latin-1")
        source = "postData-latin1"
    except UnicodeEncodeError:
        raw = value.encode("utf-8")
        source = "postData-utf8"
    return (raw, source) if len(raw) <= MAX_REQUEST_BYTES else (b"", "oversize")
