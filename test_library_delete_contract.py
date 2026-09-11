from __future__ import annotations

from pathlib import Path

import pdf_backlog
import pdf_backlog_server


def _handler() -> pdf_backlog_server.Handler:
    handler = object.__new__(pdf_backlog_server.Handler)
    handler.client_address = ("test-client", 0)
    return handler


def _write_record(library: Path, citekey: str) -> None:
    records = library / "records"
    records.mkdir(parents=True, exist_ok=True)
    (records / f"{citekey}.yaml").write_text(f"citekey: {citekey}\n")


def test_library_delete_requires_citekey():
    body = _handler()._library_action_delete("  ")

    assert body == {"ok": False, "error": "missing citekey"}


def test_library_delete_removes_record_and_backlog(monkeypatch, tmp_path):
    _write_record(tmp_path, "Miyawaki2024Attention")
    removed: list[str] = []
    logged: list[dict] = []
    monkeypatch.setattr(pdf_backlog_server, "GLEAN_LIBRARY", tmp_path)
    monkeypatch.setattr(pdf_backlog_server, "glean_delete", lambda citekey: True)
    monkeypatch.setattr(
        pdf_backlog,
        "remove",
        lambda identifier: removed.append(identifier) or True,
    )
    monkeypatch.setattr(
        pdf_backlog_server.decisions_log,
        "log_decision",
        lambda **kwargs: logged.append(kwargs),
    )

    body = _handler()._library_action_delete(
        "Miyawaki2024Attention",
        doi="10.1175/JCLI-D-23-0456.1",
        title="Attention and convection",
    )

    assert body["ok"] is True
    assert body["status"] == "removed"
    assert body["removed_from_library"] is True
    assert body["removed_from_backlog"] is True
    assert body["decision_logged"] is True
    assert removed == ["10.1175/JCLI-D-23-0456.1", "Miyawaki2024Attention"]
    assert logged == [{
        "doi": "10.1175/JCLI-D-23-0456.1",
        "user_decision": "skip",
        "title": "Attention and convection",
        "filter_decision": "",
        "filter_reason": "",
        "source": "webui-delete",
    }]


def test_library_delete_without_doi_still_removes_backlog_by_citekey(
    monkeypatch, tmp_path
):
    _write_record(tmp_path, "List1949Smithsonian")
    removed: list[str] = []
    logged: list[dict] = []
    monkeypatch.setattr(pdf_backlog_server, "GLEAN_LIBRARY", tmp_path)
    monkeypatch.setattr(pdf_backlog_server, "glean_delete", lambda citekey: True)
    monkeypatch.setattr(
        pdf_backlog,
        "remove",
        lambda identifier: removed.append(identifier) or True,
    )
    monkeypatch.setattr(
        pdf_backlog_server.decisions_log,
        "log_decision",
        lambda **kwargs: logged.append(kwargs),
    )

    body = _handler()._library_action_delete("List1949Smithsonian")

    assert body["ok"] is True
    assert body["removed_from_library"] is True
    assert body["removed_from_backlog"] is True
    assert body["decision_logged"] is False
    assert removed == ["List1949Smithsonian"]
    assert logged == []


def test_library_delete_already_removed_is_success(monkeypatch, tmp_path):
    logged: list[dict] = []
    monkeypatch.setattr(pdf_backlog_server, "GLEAN_LIBRARY", tmp_path)
    monkeypatch.setattr(pdf_backlog_server, "glean_delete", lambda citekey: False)
    monkeypatch.setattr(pdf_backlog, "remove", lambda identifier: False)
    monkeypatch.setattr(
        pdf_backlog_server.decisions_log,
        "log_decision",
        lambda **kwargs: logged.append(kwargs),
    )

    body = _handler()._library_action_delete("Missing2026Paper", doi="10.1/missing")

    assert body["ok"] is True
    assert body["status"] == "already_removed"
    assert body["removed_from_library"] is False
    assert body["removed_from_backlog"] is False
    assert body["decision_logged"] is True
    assert logged[0]["source"] == "webui-delete"


def test_library_delete_reports_failure_when_record_still_exists(
    monkeypatch, tmp_path
):
    _write_record(tmp_path, "Miyawaki2024Attention")
    monkeypatch.setattr(pdf_backlog_server, "GLEAN_LIBRARY", tmp_path)
    monkeypatch.setattr(pdf_backlog_server, "glean_delete", lambda citekey: False)
    monkeypatch.setattr(pdf_backlog, "remove", lambda identifier: False)

    body = _handler()._library_action_delete("Miyawaki2024Attention")

    assert body == {
        "ok": False,
        "error": "delete failed",
        "citekey": "Miyawaki2024Attention",
    }
