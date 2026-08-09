from pdf_backlog_server import (
    REVIEW_ADD_WORKER_TIMEOUT_S,
    _cached_operation_response,
    _remember_operation_response,
    _review_add_worker_timeout_body,
    _with_operation_ack,
)
from frontend import BACKEND_REVIEW_ADD_TIMEOUT_S, _proxy_headers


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


def test_review_add_timeouts_cover_full_worker_pipeline():
    assert REVIEW_ADD_WORKER_TIMEOUT_S == 600
    assert BACKEND_REVIEW_ADD_TIMEOUT_S == REVIEW_ADD_WORKER_TIMEOUT_S + 60


def test_review_add_worker_timeout_body_is_human_readable():
    body = _review_add_worker_timeout_body("10.1002/qj.70100", timeout_seconds=600)

    assert body == {
        "ok": False,
        "error": "worker_timeout",
        "detail": "Adding 10.1002/qj.70100 timed out after 600 seconds",
        "timeout_seconds": 600,
    }
    assert "/Users/" not in body["detail"]
    assert "worker.py" not in body["detail"]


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
