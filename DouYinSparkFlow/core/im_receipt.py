"""Read Douyin's binary ``message_send`` receipt.

``imapi.douyin.com/v1/message/send`` answers with a protobuf ``Response``, not
JSON. Only the fields that say whether the server accepted the message are
read here; everything else is skipped. Field numbers come from the live
receipt (see tests/test_im_receipt.py):

Response
    1 cmd (varint, 100 for send)       3 status_code (varint, 0 = OK)
    2 sequence_id (varint)              4 error_desc (string, "OK")
    6 body (ResponseBody)               7 log_id (string)
ResponseBody
    100 send_message_body (SendMessageResponseBody)
SendMessageResponseBody
    1 server_message_id (varint)        4 client_message_id (string)
    3 status (varint, 0 = Succeeded)    5 check_code (varint, 0 = passed)
    6 check_message (string, JSON with its own codes on refusal)

The parser is strict and fails closed. Malformed bytes (truncation, varint
overflow or non-minimal encoding, unknown wire types) return ``None``. A
receipt is accepted only when, with no decision field repeated:
cmd is 100, status_code is 0, error_desc is exactly "OK", send status is 0,
check_code is 0 or absent, check_message is absent/empty or a JSON object
(no repeated keys, at most 8 KB) whose codes are all integer zero at every
depth, the ResponseBody holds only the send body, the send body holds only
known fields, and the server assigned a non-zero message id. Anything
else is "not accepted", which keeps today's unverified handling.
"""

from __future__ import annotations

import hashlib
import json
import re

SEND_CMD = 100
_SEND_BODY_FIELD = 100
_MAX_JSON_DEPTH = 8
# Live check_message bodies are a few hundred bytes; anything far larger is not
# a shape we know and is not parsed.
MAX_CHECK_MESSAGE_BYTES = 8192
# The live ResponseBody carries only the send body.
_BODY_KNOWN_FIELDS = frozenset({_SEND_BODY_FIELD})
# Fields the live send body carries: server_message_id, status,
# client_message_id, check_code, check_message. Anything else is a schema we
# have not seen and the receipt is not accepted.
_SEND_KNOWN_FIELDS = frozenset({1, 3, 4, 5, 6})
# IDs are useful to correlate a receipt-only send with the later read-only
# history check.  Keep the projection deliberately narrow: protobuf already
# bounds server_message_id to uint64, while the client id is a short ASCII token
# in the live schema.  In particular, never turn field 4 into arbitrary text.
MAX_CLIENT_MESSAGE_ID_BYTES = 128
_CLIENT_MESSAGE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*\Z")
_CHECK_CODE_KEYS = ("status_code", "check_code", "raw_check_code", "err_no", "error_code")
# Diagnostic text is deliberately narrow. These values are useful operator-facing
# refusal hints; arbitrary server fields are never persisted.
_CHECK_HINT_PATHS = (
    # Platform-facing refusal tips only. Generic message/text/title keys may hold
    # chat content and are deliberately excluded.
    ("tips",),
    ("toast",),
    ("reason",),
    ("error_msg",),
    ("err_msg",),
    ("status_msg", "msg_content", "tips"),
)
_CHECK_MESSAGE_TYPE_PATH = ("status_msg", "msg_type")
# These keys are platform decision metadata, not arbitrary response fields. Values
# are persisted only when they are short scalars or recursively decoded JSON with
# the same allow-list; message text, IDs and unknown values stay discarded.
_CHECK_DECISION_KEYS = (
    "decision_type",
    "decision_conf",
    "popup_conf",
    "identity_verification_decision",
)
_CHECK_NESTED_DECISION_KEYS = ("type", "code", "status", "verify_type", "enabled", "show", "need_verify", "action", "style")
_CHECK_DECISION_TOKENS = frozenset({
    "0", "1", "2", "3", "allow", "allowed", "block", "blocked", "cooldown",
    "default", "deny", "denied", "identity", "identity_verification", "none",
    "normal", "pass", "popup", "reject", "rejected", "risk", "risk_control",
    "toast", "unknown", "verify", "verification",
})
_CHECK_HINT_MAX_CHARS = 160
_CHECK_HINT_TOTAL_CHARS = 320
_CHECK_SHAPE_MAX_ITEMS = 32
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_LONG_IDENTIFIER_RE = re.compile(r"(?<![\w-])[A-Za-z0-9_-]{25,}(?![\w-])")
_LONG_NUMBER_RE = re.compile(r"(?<!\d)\d{10,}(?!\d)")


class _Malformed(ValueError):
    pass


def _read_varint(data, pos):
    """Canonical protobuf varint: at most 10 bytes, fits in 64 bits, minimal."""
    value = 0
    start = pos
    for index in range(10):
        if pos >= len(data):
            raise _Malformed("truncated varint")
        byte = data[pos]
        pos += 1
        if index == 9 and byte > 0x01:
            raise _Malformed("varint overflows 64 bits")
        value |= (byte & 0x7F) << (7 * index)
        if not byte & 0x80:
            if byte == 0 and pos - start > 1:
                raise _Malformed("non-minimal varint")
            return value, pos
    raise _Malformed("varint longer than 10 bytes")


def _fields(data):
    """Yield (field_number, wire_type, value) for one message; raise if malformed."""
    pos = 0
    end = len(data)
    while pos < end:
        key, pos = _read_varint(data, pos)
        field, wire = key >> 3, key & 0x07
        if field == 0:
            raise _Malformed("field 0")
        if wire == 0:
            value, pos = _read_varint(data, pos)
        elif wire == 1:
            if pos + 8 > end:
                raise _Malformed("truncated fixed64")
            value, pos = data[pos:pos + 8], pos + 8
        elif wire == 2:
            length, pos = _read_varint(data, pos)
            if pos + length > end:
                raise _Malformed("truncated bytes")
            value, pos = data[pos:pos + length], pos + length
        elif wire == 5:
            if pos + 4 > end:
                raise _Malformed("truncated fixed32")
            value, pos = data[pos:pos + 4], pos + 4
        else:
            raise _Malformed(f"wire type {wire}")
        yield field, wire, value


def _message(data, decision_fields=()):
    """Field map; a repeated decision field makes the whole body unreadable."""
    out = {}
    for field, wire, value in _fields(data):
        if field in out:
            if field in decision_fields:
                raise _Malformed(f"decision field {field} repeated")
            continue  # repeated non-decision field: keep the first, ignore
        out[field] = (wire, value)
    return out


_OUTER_DECISION_FIELDS = (1, 3, 4, 6)
_BODY_DECISION_FIELDS = (_SEND_BODY_FIELD,)
_SEND_DECISION_FIELDS = (1, 3, 5, 6)


def _varint_field(msg, number):
    item = msg.get(number)
    if item is None:
        return None
    wire, value = item
    if wire != 0:
        raise _Malformed(f"field {number} is not a varint")
    return value


def _bytes_field(msg, number):
    item = msg.get(number)
    if item is None:
        return None
    wire, value = item
    if wire != 2:
        raise _Malformed(f"field {number} is not length-delimited")
    return bytes(value)


def _text(value):
    return value.decode("utf-8", errors="replace") if value is not None else ""


def _strict_text(value):
    """UTF-8 text or None when absent; undecodable bytes are malformed."""
    if value is None:
        return None
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _Malformed("field is not UTF-8") from exc


def _id_fingerprint(value):
    """Stable bounded correlation token; raw receipt identifiers never escape."""
    return hashlib.sha256(value).hexdigest() if value else None


def _client_message_id_projection(items):
    """Strictly project field 4 without changing send acceptance semantics.

    Field 4 is diagnostic rather than an acceptance decision. Repetition, a
    wrong wire type, invalid UTF-8, an unexpected shape, or excess length yields
    only ``invalid``/``ambiguous`` diagnostics; the existing server acceptance
    fields retain their historic meaning.
    """
    if not items:
        return None, "missing"
    if len(items) != 1:
        return None, "ambiguous"
    wire, value = items[0]
    if wire != 2:
        return None, "invalid"
    value = bytes(value)
    if not 1 <= len(value) <= MAX_CLIENT_MESSAGE_ID_BYTES:
        return None, "invalid"
    try:
        text = value.decode("utf-8")
    except UnicodeDecodeError:
        return None, "invalid"
    if not _CLIENT_MESSAGE_ID_RE.fullmatch(text):
        return None, "invalid"
    if re.fullmatch(
        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-5][0-9a-fA-F]{3}-[89aAbB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}",
        text,
    ):
        shape = "uuid"
    else:
        shape = "opaque"
    return _id_fingerprint(value), shape


def _raw_text_codes(text):
    codes = {}
    for key in _CHECK_CODE_KEYS:
        match = re.search(rf'"{key}"\s*:\s*(-?\d+)', text)
        if match and int(match.group(1)):
            codes[key] = int(match.group(1))
    return codes


def _integral_code(value):
    """The code for a JSON integer; None (not understood) for anything else.

    Strings are refused too, even "0": the live refusal uses JSON integers, and
    a code in another type is a shape we have not seen.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


class _DuplicateKey(ValueError):
    pass


def _no_duplicate_keys(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise _DuplicateKey(key)
        out[key] = value
    return out


def _json_value_at(data, path):
    node = data
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node


def _value_type(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    return type(value).__name__


def _check_message_shape(data):
    """Types for fixed diagnostic paths only; dynamic server keys never persist."""
    paths = list(_CHECK_HINT_PATHS) + [
        _CHECK_MESSAGE_TYPE_PATH,
        ("status_code",),
        ("check_code",),
        ("raw_check_code",),
        ("err_no",),
        ("error_code",),
        ("decision_type",),
        ("decision_conf",),
        ("popup_conf",),
        ("identity_verification_decision",),
        ("extra",),
        ("status_msg", "msg_content", "template"),
    ]
    shape = []
    seen = set()
    for path in paths:
        value = _json_value_at(data, path)
        if value is None:
            continue
        item = ".".join(path) + ":" + _value_type(value)
        if item not in seen:
            seen.add(item)
            shape.append(item)
        if len(shape) >= _CHECK_SHAPE_MAX_ITEMS:
            break
    return shape


def _sanitize_check_hint(value):
    if not isinstance(value, str):
        return ""
    text = _CONTROL_RE.sub(" ", value)
    text = " ".join(text.split())
    text = _URL_RE.sub("[url]", text)
    text = _LONG_IDENTIFIER_RE.sub("[id]", text)
    text = _LONG_NUMBER_RE.sub("[id]", text)
    return text[:_CHECK_HINT_MAX_CHARS]


def _short_decision_scalar(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and -(2 ** 31) <= value < 2 ** 31:
        return value
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > 80:
        return None
    normalized = value.lower()
    return normalized if normalized in _CHECK_DECISION_TOKENS else None


def _embedded_json(value):
    if not isinstance(value, str) or not value.strip() or len(value.encode("utf-8")) > 4096:
        return None
    try:
        decoded = json.loads(value, object_pairs_hook=_no_duplicate_keys)
    except (ValueError, RecursionError):
        return None
    return decoded if isinstance(decoded, (dict, list)) else None


def _decision_metadata(data):
    metadata = {}
    for key in _CHECK_DECISION_KEYS:
        value = data.get(key)
        scalar = _short_decision_scalar(value)
        if scalar is not None:
            metadata[key] = scalar
            continue
        embedded = _embedded_json(value)
        if isinstance(embedded, dict):
            selected = {}
            for nested_key in _CHECK_NESTED_DECISION_KEYS:
                nested = _short_decision_scalar(embedded.get(nested_key))
                if nested is not None:
                    selected[nested_key] = nested
            if selected:
                metadata[key] = selected
    return metadata


def _presence_summary(value):
    summary = {"present": value is not None, "type": _value_type(value)}
    if isinstance(value, (list, dict)):
        summary["count"] = min(len(value), 999)
    return summary


def _template_metadata(data):
    value = _json_value_at(data, ("status_msg", "msg_content", "template"))
    return _presence_summary(value)


def _check_message_diagnostics(data):
    hints = []
    used = 0
    for path in _CHECK_HINT_PATHS:
        value = _json_value_at(data, path)
        hint = _sanitize_check_hint(value)
        if not hint:
            continue
        remaining = _CHECK_HINT_TOTAL_CHARS - used
        if remaining <= 0:
            break
        hint = hint[:remaining]
        hints.append({"source": ".".join(path), "text": hint})
        used += len(hint)
    message_type = _json_value_at(data, _CHECK_MESSAGE_TYPE_PATH)
    if isinstance(message_type, bool) or not isinstance(message_type, (int, str)):
        message_type = None
    elif isinstance(message_type, str):
        message_type = message_type.strip()[:40] or None
    return {
        "hintPresent": bool(hints),
        "hints": hints,
        "messageType": message_type,
        "shape": _check_message_shape(data),
        "decisions": _decision_metadata(data),
        "extra": _presence_summary(data.get("extra")),
        "template": _template_metadata(data),
    }


def _check_message_details(text):
    """Return acceptance semantics plus bounded, sanitized diagnostics."""
    empty_diagnostics = {
        "hintPresent": False,
        "hints": [],
        "messageType": None,
        "shape": [],
        "decisions": {},
        "extra": {"present": False, "type": "null"},
        "template": {"present": False, "type": "null"},
    }
    if not text:
        return True, {}, empty_diagnostics
    if len(text.encode("utf-8", errors="replace")) > MAX_CHECK_MESSAGE_BYTES:
        return False, _raw_text_codes(text[:MAX_CHECK_MESSAGE_BYTES]), empty_diagnostics
    try:
        # Repeated keys (after JSON unescaping) would let a later value hide an
        # earlier refusal code, so the whole message is "not understood".
        data = json.loads(text, object_pairs_hook=_no_duplicate_keys)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        return False, _raw_text_codes(text), empty_diagnostics
    codes = {}
    understood = True
    stack = [(data, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > _MAX_JSON_DEPTH:
            understood = False
            continue
        if isinstance(node, dict):
            for key, value in node.items():
                if key in _CHECK_CODE_KEYS:
                    code = _integral_code(value)
                    if code is None:
                        understood = False
                    elif code:
                        codes.setdefault(key, code)
                elif isinstance(value, (dict, list)):
                    stack.append((value, depth + 1))
        elif isinstance(node, list):
            stack.extend((item, depth + 1) for item in node if isinstance(item, (dict, list)))
    if not understood and not codes:
        codes = _raw_text_codes(text)
    return understood, codes, _check_message_diagnostics(data)


def _check_message_codes(text):
    """Compatibility wrapper returning only acceptance and non-zero codes."""
    understood, codes, _diagnostics = _check_message_details(text)
    return understood, codes


def parse_send_response(raw):
    """Summary of a binary send receipt, or ``None`` when it is not one.

    Returns the existing acceptance fields plus bounded ID fingerprints and a
    closed client-id shape. ``ok`` is True only for an unambiguous acceptance;
    client id presence/shape is diagnostic and does not add a new requirement.
    """
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        return None
    data = bytes(raw)
    if data[:1] in (b"{", b"["):
        return None  # JSON body: the JSON reader handles it
    try:
        outer = _message(data, _OUTER_DECISION_FIELDS)
        cmd = _varint_field(outer, 1)
        status_code = _varint_field(outer, 3)
        error_desc = _strict_text(_bytes_field(outer, 4))
        log_id = _text(_bytes_field(outer, 7))
        body_bytes = _bytes_field(outer, 6)
        send = None
        send_fields = []
        unknown_body_fields = False
        if body_bytes is not None:
            body = _message(body_bytes, _BODY_DECISION_FIELDS)
            unknown_body_fields = bool(set(body) - _BODY_KNOWN_FIELDS)
            send_bytes = _bytes_field(body, _SEND_BODY_FIELD)
            if send_bytes is not None:
                # Parse decision fields with the existing strict duplicate rules,
                # but retain all field-4 occurrences for its bounded diagnostic
                # projection instead of allowing it to alter acceptance.
                send_fields = list(_fields(send_bytes))
                send = _message(send_bytes, _SEND_DECISION_FIELDS)
        unknown_send_fields = bool(send is not None and set(send) - _SEND_KNOWN_FIELDS)
        send_status = check_code = None
        server_message_id = None
        server_message_fingerprint = None
        client_message_fingerprint = None
        client_message_id_shape = "missing"
        has_message_id = False
        check_understood, check_codes = True, {}
        check_diagnostics = {
            "hintPresent": False,
            "hints": [],
            "messageType": None,
            "shape": [],
            "decisions": {},
            "extra": {"present": False, "type": "null"},
            "template": {"present": False, "type": "null"},
        }
        if send is not None:
            server_message_id = _varint_field(send, 1)
            has_message_id = bool(server_message_id)
            if server_message_id is not None:
                server_message_fingerprint = _id_fingerprint(str(server_message_id).encode("ascii"))
            send_status = _varint_field(send, 3)
            client_message_fingerprint, client_message_id_shape = _client_message_id_projection(
                [(wire, value) for field, wire, value in send_fields if field == 4]
            )
            check_code = _varint_field(send, 5)
            check_understood, check_codes, check_diagnostics = _check_message_details(
                _strict_text(_bytes_field(send, 6)) or ""
            )
    except _Malformed:
        return None
    if cmd is None and status_code is None and send is None:
        return None  # nothing we recognise: not this message type
    ok = bool(
        cmd == SEND_CMD
        and status_code == 0
        and error_desc == "OK"
        and send is not None
        and send_status == 0
        and (check_code in (None, 0))
        and check_understood
        and not check_codes
        and not unknown_send_fields
        and not unknown_body_fields
        and has_message_id
    )
    return {
        "ok": ok,
        "cmd": cmd,
        "statusCode": status_code,
        "errorDesc": (error_desc or "")[:80],
        "sendStatus": send_status,
        "checkCode": check_code,
        "hasServerMessageId": has_message_id,
        "serverMessageFingerprint": server_message_fingerprint,
        "clientMessageFingerprint": client_message_fingerprint,
        "clientMessageIdShape": client_message_id_shape,
        "checkCodes": check_codes,
        "checkHintPresent": check_diagnostics["hintPresent"],
        "checkHints": check_diagnostics["hints"],
        "checkMessageType": check_diagnostics["messageType"],
        "checkMessageShape": check_diagnostics["shape"],
        "checkDecision": check_diagnostics["decisions"],
        "checkExtra": check_diagnostics["extra"],
        "checkTemplate": check_diagnostics["template"],
        # Diagnostic refusal provenance only; does not alter acceptance. A raw
        # numeric match inside malformed JSON/unknown schema is not a known
        # embedded rejection suitable for an automatic retry policy.
        "refusalUnderstood": bool(
            cmd == SEND_CMD and status_code == 0 and error_desc == "OK"
            and send is not None and check_understood and check_codes
            and not unknown_send_fields and not unknown_body_fields
        ),
        "logId": log_id[:120],
    }
