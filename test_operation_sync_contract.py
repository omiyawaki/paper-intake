from pdf_backlog_server import (
    _cached_operation_response,
    _remember_operation_response,
    _with_operation_ack,
)
from frontend import _proxy_headers


def test_operation_ack_is_added_when_header_present():
    body = _with_operation_ack(
        {"ok": True, "citekey": "Abdi2026Hrrrcast"},
        operation_id="123e4567-e89b-12d3-a456-426614174000",
    )

    assert body["operation_id"] == "123e4567-e89b-12d3-a456-426614174000"
    assert body["operation_status"] == "acknowledged"
    assert body["citekey"] == "Abdi2026Hrrrcast"


def test_operation_ack_does_not_mutate_body_without_header():
    original = {"ok": True}

    body = _with_operation_ack(original, operation_id="")

    assert body == {"ok": True}
    assert body is not original


def test_frontend_proxy_forwards_operation_id_header():
    headers = _proxy_headers(
        {
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Glean-Operation-ID": "abc",
        }
    )

    assert headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert headers["X-Glean-Operation-ID"] == "abc"


def test_operation_response_cache_replays_acknowledged_result():
    operation_id = "cache-test"
    assert _cached_operation_response(operation_id) is None

    _remember_operation_response(
        operation_id,
        200,
        {"ok": True, "citekey": "Abdi2026Hrrrcast"},
    )

    assert _cached_operation_response(operation_id) == (
        200,
        {"ok": True, "citekey": "Abdi2026Hrrrcast"},
    )
