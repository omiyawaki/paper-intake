from pathlib import Path

import pdf_backlog_server


def test_library_changed_paths_include_the_wal(monkeypatch, tmp_path):
    index = tmp_path / "index.sqlite"
    monkeypatch.setenv("GLEAN_INDEX", str(index))

    paths = pdf_backlog_server.library_changed_paths()

    home_index = Path.home() / "Library" / "Caches" / "glean" / "index.sqlite"
    assert home_index in paths
    assert Path(str(home_index) + "-wal") in paths
    assert index in paths
    assert Path(str(index) + "-wal") in paths
    assert Path(str(index) + "-shm") not in paths


def test_review_add_worker_failure_does_not_broadcast(monkeypatch):
    from subprocess import CompletedProcess
    import tempfile

    import decisions
    import review_queue

    old_queue_path = review_queue.QUEUE_PATH
    old_decisions_path = decisions.DECISIONS_PATH
    with tempfile.TemporaryDirectory() as tmp:
        queue = Path(tmp) / "review_queue.md"
        decision_log = Path(tmp) / "decisions.jsonl"
        review_queue.QUEUE_PATH = queue
        decisions.DECISIONS_PATH = str(decision_log)
        queue.write_text("")
        decision_log.write_text("")

        def fake_run(*args, **kwargs):
            return CompletedProcess(args=args[0], returncode=1, stdout="", stderr="nope")

        events = []
        monkeypatch.setattr(pdf_backlog_server.subprocess, "run", fake_run)
        monkeypatch.setattr(pdf_backlog_server, "_sse_broadcast", events.append)
        handler = object.__new__(pdf_backlog_server.Handler)
        handler.client_address = ("test-client", 0)
        try:
            body = handler._review_action_add("10.1/FAIL", require_queue_entry=False)
            assert body["ok"] is False
            assert events == []
        finally:
            review_queue.QUEUE_PATH = old_queue_path
            decisions.DECISIONS_PATH = old_decisions_path


def test_review_add_work_type_skip_is_not_a_library_change(monkeypatch):
    from subprocess import CompletedProcess
    import tempfile

    import decisions
    import review_queue

    old_queue_path = review_queue.QUEUE_PATH
    old_decisions_path = decisions.DECISIONS_PATH
    with tempfile.TemporaryDirectory() as tmp:
        queue = Path(tmp) / "review_queue.md"
        decision_log = Path(tmp) / "decisions.jsonl"
        review_queue.QUEUE_PATH = queue
        decisions.DECISIONS_PATH = str(decision_log)
        queue.write_text("")
        decision_log.write_text("")

        def fake_run(*args, **kwargs):
            return CompletedProcess(
                args=args[0],
                returncode=0,
                stdout="  SKIPPED_WORK_TYPE            10.1109/IGARSS47720.2021.9553249\n",
                stderr="SKIPPED (work type): 10.1109/IGARSS47720.2021.9553249 — conference/proceedings work type: proceedings-article\n",
            )

        events = []
        monkeypatch.setattr(pdf_backlog_server.subprocess, "run", fake_run)
        monkeypatch.setattr(pdf_backlog_server, "_sse_broadcast", events.append)
        handler = object.__new__(pdf_backlog_server.Handler)
        handler.client_address = ("test-client", 0)
        try:
            body = handler._review_action_add(
                "10.1109/IGARSS47720.2021.9553249",
                require_queue_entry=False,
            )
            assert body["ok"] is False
            assert body["error"] == "worker_skipped"
            assert events == []
        finally:
            review_queue.QUEUE_PATH = old_queue_path
            decisions.DECISIONS_PATH = old_decisions_path
