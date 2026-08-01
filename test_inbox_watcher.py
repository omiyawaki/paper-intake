from __future__ import annotations

import inbox_watcher


def test_main_surfaces_documents_privacy_denial(monkeypatch, tmp_path) -> None:
    messages: list[str] = []
    monkeypatch.setattr(inbox_watcher, "INTAKE_DIR", tmp_path)
    monkeypatch.setattr(inbox_watcher, "log", messages.append)

    def denied(_path):
        raise PermissionError("Operation not permitted")

    monkeypatch.setattr(inbox_watcher.os, "listdir", denied)

    assert inbox_watcher.main() == 1
    assert len(messages) == 1
    assert "TCC_BLOCKED" in messages[0]
    assert "ToolsPythonRunner.app" in messages[0]
