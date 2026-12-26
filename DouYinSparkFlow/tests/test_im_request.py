"""Offline metadata-only request protobuf diagnostics."""
import base64
import json

from core import im_request


def vi(value):
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def key(field, wire):
    return vi((field << 3) | wire)


def vf(field, value):
    return key(field, 0) + vi(value)


def bf(field, value):
    if isinstance(value, str):
        value = value.encode()
    return key(field, 2) + vi(len(value)) + value


def map_field(field, name, value):
    return bf(field, bf(1, name) + bf(2, value))


def request_fixture():
    content = json.dumps({"aweType": 774, "text": "PRIVATE MESSAGE", "type": 0}, separators=(",", ":"))
    send = (
        bf(1, "conversation-private-id") + vf(2, 1) + vf(3, 99887766)
        + bf(4, content) + map_field(5, "s:send_response_check_msg", "PRIVATE EXT")
        + vf(6, 7) + bf(7, "PRIVATE TICKET")
        + bf(8, "c97ebf0a-0000-4000-8000-000000000000")
        + map_field(12, "client-key", "PRIVATE CLIENT EXT")
    )
    body = bf(100, send)
    outer = (
        vf(1, 100) + vf(2, 77) + bf(3, "1.2.3") + bf(4, "PRIVATE TOKEN")
        + vf(6, 1) + bf(7, "420") + bf(8, body) + bf(9, "PRIVATE DEVICE")
        + bf(10, "web") + bf(11, "douyin_creator") + bf(12, "pc")
        + bf(13, "linux") + bf(14, "1000")
        + map_field(15, "identity_security_token", json.dumps({"token": "PRIVATE IDENTITY"}))
        + map_field(15, "identity_security_device_id", "9988776655")
        + map_field(15, "identity_security_aid", "2906")
        + map_field(15, "aid_new", "2906") + vf(18, 1)
    )
    return outer


def test_parse_send_request_projects_structure_and_keyed_correlations_only():
    raw = request_fixture()
    result = im_request.parse_send_request(raw, b"k" * 32)
    assert result["known"] is True
    assert result["cmd"] == 100
    assert result["messageType"] == 7
    assert result["conversationType"] == 1
    assert result["ticketPresent"] is True
    assert result["ticketBytes"] == len("PRIVATE TICKET")
    assert result["content"]["json"] is True
    assert result["content"]["keys"] == ["aweType", "text", "type"]
    assert result["content"]["textBytes"] == len("PRIVATE MESSAGE")
    assert result["headers"]["flags"]["identity_security_token"] is True
    assert result["extKeys"] == ["s:send_response_check_msg"]
    serialized = json.dumps(result, sort_keys=True)
    for secret in ("PRIVATE", "conversation-private-id", "99887766", "c97ebf0a"):
        assert secret not in serialized


def test_identity_security_gate_validates_values_and_keyed_fingerprints():
    key_value = b"z" * 32
    result = im_request.identity_security_fingerprint(request_fixture(), key_value)
    assert result["valid"] is True
    assert result["reason"] == "ok"
    assert result["tokenShape"] == "json_token"
    assert result["deviceShape"] == "decimal"
    assert len(result["tokenHmac"]) == 24
    serialized = json.dumps(result, sort_keys=True)
    assert "PRIVATE" not in serialized
    assert "9988776655" not in serialized


def test_identity_security_injection_preserves_every_unrelated_raw_field():
    raw = request_fixture() + b"\x98\x06\x81\x00" + b"\xa5\x06\x01\x02\x03\x04"
    identity = {
        "identity_security_token", "identity_security_device_id", "identity_security_aid"
    }
    before = []
    for number, wire, value, raw_field in im_request._raw_field_spans(raw):
        if number == 15 and wire == 2:
            entry = im_request._message(value)
            name = im_request._strict_text(im_request._bytes_field(entry, 1)).strip().lower()
            if name in identity:
                continue
        before.append(raw_field)
    injected = im_request.inject_identity_security_headers(raw, {
        "identity_security_token": json.dumps({"token": "FRESH TOKEN"}, separators=(",", ":")),
        "identity_security_device_id": "1122334455",
        "identity_security_aid": "2906",
    })
    after = []
    for number, wire, value, raw_field in im_request._raw_field_spans(injected):
        if number == 15 and wire == 2:
            entry = im_request._message(value)
            name = im_request._strict_text(im_request._bytes_field(entry, 1)).strip().lower()
            if name in identity:
                continue
        after.append(raw_field)
    assert after == before


def test_identity_security_injection_replaces_missing_headers_once():
    raw = request_fixture()
    stripped = raw
    for entry in (
        map_field(15, "identity_security_token", json.dumps({"token": "PRIVATE IDENTITY"})),
        map_field(15, "identity_security_device_id", "9988776655"),
        map_field(15, "identity_security_aid", "2906"),
    ):
        stripped = stripped.replace(entry, b"")
    injected = im_request.inject_identity_security_headers(stripped, {
        "identity_security_token": json.dumps({"token": "FRESH TOKEN"}),
        "identity_security_device_id": "1122334455",
        "identity_security_aid": "2906",
    })
    result = im_request.identity_security_fingerprint(injected, b"y" * 32)
    assert result["valid"] is True
    projection = im_request.parse_send_request(injected, b"y" * 32)
    assert all(projection["headers"]["flags"][name] for name in (
        "identity_security_token", "identity_security_device_id", "identity_security_aid"))
    serialized = json.dumps(projection, sort_keys=True)
    assert "FRESH TOKEN" not in serialized
    assert "1122334455" not in serialized


def test_identity_security_gate_rejects_duplicate_and_invalid_values():
    raw = request_fixture() + map_field(15, "identity_security_aid", "2906")
    result = im_request.identity_security_fingerprint(raw, b"z" * 32)
    assert result["valid"] is False
    assert result["reason"] == "duplicate_identity_header"
    bad = request_fixture().replace(
        map_field(15, "identity_security_device_id", "9988776655"),
        map_field(15, "identity_security_device_id", "not-decimal"),
    )
    assert im_request.identity_security_fingerprint(bad, b"z" * 32)["reason"] == "invalid_identity_device"


def test_without_key_no_identifier_or_content_digests_are_emitted():
    result = im_request.parse_send_request(request_fixture())
    assert result["known"] is True
    assert result["requestHmac"] is None
    assert result["ticketHmac"] is None
    assert result["conversationIdHmac"] is None
    assert result["content"]["hmac"] is None


def test_request_bytes_prefers_binary_entries_and_never_guesses_postdata_base64():
    raw = request_fixture()
    value, source = im_request.request_bytes({
        "postDataEntries": [{"bytes": base64.b64encode(raw).decode()}],
        "postData": "ignored",
    })
    assert (value, source) == (raw, "postDataEntries")
    value, source = im_request.request_bytes({"postData": "YWJjZA=="})
    assert value == b"YWJjZA=="
    assert source == "postData-latin1"


def test_malformed_unknown_and_oversize_fail_closed():
    assert im_request.parse_send_request(b"not protobuf", b"k" * 32) is None
    assert im_request.parse_send_request(request_fixture() + bf(8, b"duplicate"), b"k" * 32) is None
    value, source = im_request.request_bytes({"postData": "x" * (im_request.MAX_REQUEST_BYTES + 1)})
    assert value == b""
    assert source == "oversize"
