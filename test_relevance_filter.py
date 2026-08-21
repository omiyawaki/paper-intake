import json
import subprocess
from pathlib import Path

import pytest

import relevance_filter as rf


def _verdict(backend, decision="save", confidence="high", reason="reason"):
    return rf.Verdict(
        decision=decision,
        confidence=confidence,
        reason=reason,
        backend=backend,
        model="test",
        latency_s=1.0,
    )


def test_reconcile_reason_starts_with_all_backend_votes():
    verdicts = [
        _verdict("claude", reason="c" * 240),
        _verdict("codex", reason="o" * 240),
        _verdict("gemini", reason="e" * 240),
        _verdict("grok", reason="g" * 240),
    ]

    result = rf.reconcile(*verdicts)

    head = result.reason[:240]
    assert "votes:" in head
    assert "claude=save/high" in head
    assert "codex=save/high" in head
    assert "gemini=save/high" in head
    assert "grok=save/high" in head


def test_consensus_defaults_to_grok_only(monkeypatch):
    """Default consensus mode uses only Grok, no longer requires all four backends."""
    monkeypatch.setattr(rf, "build_prompt", lambda meta: "prompt")
    
    def grok(_prompt, _model):
        return _verdict("grok")
    
    monkeypatch.setattr(
        rf,
        "_BACKEND_FNS",
        {
            "grok": grok,
            # Other backends not called
        },
    )
    
    result = rf.classify_paper(
        rf.PaperMeta(title="T", authors="A"),
        backend="consensus",
    )
    
    assert result.backend == "grok"
    assert result.decision == "save"


def test_consensus_with_allowlist_uses_specified_backends(monkeypatch):
    """Consensus with allowlist uses only the specified backends."""
    monkeypatch.setattr(rf, "build_prompt", lambda meta: "prompt")
    
    monkeypatch.setattr(
        rf,
        "_BACKEND_FNS",
        {
            "claude": lambda _p, _m: _verdict("claude"),
            "codex": lambda _p, _m: _verdict("codex"),
            "gemini": lambda _p, _m: _verdict("gemini"),
            "grok": lambda _p, _m: _verdict("grok"),
        },
    )
    
    result = rf.classify_paper(
        rf.PaperMeta(title="T", authors="A"),
        backend="consensus",
        backend_allowlist=["grok", "claude"],
        parallel=False,
    )
    
    assert result.backend == "grok+claude"


def test_consensus_grok_missing_fails_with_clear_error(monkeypatch):
    """When Grok is missing and no allowlist provided, fail with clear error."""
    monkeypatch.setattr(rf, "build_prompt", lambda meta: "prompt")
    monkeypatch.setattr(rf, "_BACKEND_FNS", {})  # No backends available
    
    try:
        rf.classify_paper(
            rf.PaperMeta(title="T", authors="A"),
            backend="consensus",
        )
        assert False, "Expected RuntimeError"
    except RuntimeError as e:
        assert "Grok backend is not available" in str(e)
        assert "grok CLI is required" in str(e)


def test_consensus_logs_expected_backend_unavailable_as_skip(monkeypatch, capsys):
    """When one backend is unavailable but others succeed, continue with the rest."""
    monkeypatch.setattr(rf, "build_prompt", lambda meta: "prompt")

    def claude(_prompt, _model):
        raise rf.BackendUnavailable("p-mode unavailable")

    monkeypatch.setattr(
        rf,
        "_BACKEND_FNS",
        {
            "claude": claude,
            "codex": lambda _prompt, _model: _verdict("codex"),
            "gemini": lambda _prompt, _model: _verdict("gemini"),
            "grok": lambda _prompt, _model: _verdict("grok"),
        },
    )

    result = rf.classify_paper(
        rf.PaperMeta(title="T", authors="A"),
        backend="consensus",
        backend_allowlist=["claude", "codex", "gemini", "grok"],
        parallel=False,
    )

    assert result.backend == "codex+gemini+grok"
    err = capsys.readouterr().err
    assert "INFO: claude backend skipped: p-mode unavailable" in err
    assert "WARN: claude backend failed" not in err


def test_claude_non_haiku_skips_when_heartbeat_state_marks_pmode_unavailable(
    tmp_path, monkeypatch
):
    state = tmp_path / "claude-pmode.state"
    state.write_text("status=unavailable\nreason=usage_credits_required\n")
    monkeypatch.setenv("PAPER_INTAKE_CLAUDE_STATE", str(state))

    def fail_run(*_args, **_kwargs):
        raise AssertionError("claude subprocess should not run")

    monkeypatch.setattr(rf.subprocess, "run", fail_run)

    with pytest.raises(rf.BackendUnavailable):
        rf.classify_with_claude("prompt", model="sonnet")


def test_claude_haiku_runs_when_default_pmode_state_is_unavailable(
    tmp_path, monkeypatch
):
    state = tmp_path / "claude-pmode.state"
    state.write_text("status=unavailable\nreason=usage_credits_required\n")
    monkeypatch.setenv("PAPER_INTAKE_CLAUDE_STATE", str(state))

    def fake_run(cmd, input, capture_output, text, timeout):
        assert "--model" in cmd
        assert cmd[cmd.index("--model") + 1] == "haiku"
        payload = {
            "structured_output": {
                "decision": "save",
                "confidence": "high",
                "reason": "test",
            }
        }
        return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

    monkeypatch.setattr(rf.subprocess, "run", fake_run)

    result = rf.classify_with_claude("prompt", model="haiku")

    assert result.backend == "claude"
    assert result.model == "haiku"


def test_gemini_invocation_uses_antigravity_cli(monkeypatch):
    calls = []

    def fake_run(cmd, capture_output, text, timeout):
        calls.append(cmd)
        payload = {
            "decision": "save",
            "confidence": "high",
            "reason": "test",
        }
        return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

    monkeypatch.setattr(rf.subprocess, "run", fake_run)

    result = rf.classify_with_gemini("prompt", model="Gemini 3.5 Flash (Low)")

    assert result.backend == "gemini"
    assert calls[0][0] == "agy"
    assert "--print" in calls[0]
    assert calls[0][calls[0].index("--print") + 1] == "prompt"
    assert "--sandbox" in calls[0]
    assert calls[0][calls[0].index("--model") + 1] == "Gemini 3.5 Flash (Low)"


def test_gemini_missing_antigravity_cli_is_expected_skip(monkeypatch):
    def fake_run(*_args, **_kwargs):
        raise FileNotFoundError("agy")

    monkeypatch.setattr(rf.subprocess, "run", fake_run)

    with pytest.raises(rf.BackendUnavailable):
        rf.classify_with_gemini("prompt")


def test_gemini_antigravity_auth_prompt_is_expected_skip(monkeypatch):
    def fake_run(cmd, capture_output, text, timeout):
        return subprocess.CompletedProcess(
            cmd,
            0,
            "Authentication required. Please visit the URL to log in.\n"
            "Error: authentication timed out.\n",
            "",
        )

    monkeypatch.setattr(rf.subprocess, "run", fake_run)

    with pytest.raises(rf.BackendUnavailable):
        rf.classify_with_gemini("prompt")


def test_gemini_antigravity_auth_timeout_is_expected_skip(monkeypatch):
    def fake_run(cmd, capture_output, text, timeout):
        raise subprocess.TimeoutExpired(
            cmd,
            timeout,
            output="Authentication required. Please visit the URL to log in.\n",
            stderr="Waiting for authentication.\n",
        )

    monkeypatch.setattr(rf.subprocess, "run", fake_run)

    with pytest.raises(rf.BackendUnavailable):
        rf.classify_with_gemini("prompt", timeout=10)


def test_grok_invocation_uses_neutral_cwd_and_json_classifier_flags(monkeypatch):
    calls = []

    def fake_run(cmd, capture_output, text, timeout):
        calls.append(cmd)
        payload = {
            "text": json.dumps(
                {
                    "decision": "skip",
                    "confidence": "high",
                    "reason": "test",
                }
            )
        }
        return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

    monkeypatch.setenv("PAPER_INTAKE_GROK_CWD", "/tmp/paper-intake-grok-test")
    monkeypatch.setattr(rf.subprocess, "run", fake_run)

    result = rf.classify_with_grok("prompt")

    assert result.backend == "grok"
    assert calls[0][calls[0].index("--output-format") + 1] == "json"
    assert calls[0][calls[0].index("--cwd") + 1] == "/tmp/paper-intake-grok-test"
    assert "--verbatim" in calls[0]
    assert "--no-plan" in calls[0]


def test_grok_retries_plain_output_when_json_wrapper_has_empty_text(monkeypatch):
    calls = []

    def fake_run(cmd, capture_output, text, timeout):
        calls.append(cmd)
        if "--output-format" in cmd and cmd[cmd.index("--output-format") + 1] == "json":
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"text": ""}), "")
        return subprocess.CompletedProcess(
            cmd,
            0,
            json.dumps(
                {
                    "decision": "skip",
                    "confidence": "high",
                    "reason": "test",
                }
            ),
            "",
        )

    monkeypatch.setattr(rf.subprocess, "run", fake_run)

    result = rf.classify_with_grok("prompt")

    assert result.backend == "grok"
    assert len(calls) == 2
    assert calls[1][calls[1].index("--output-format") + 1] == "plain"


def test_codex_retries_with_fallback_model_when_cli_requires_newer_version(monkeypatch):
    calls = []

    def fake_run(cmd, input, capture_output, text, timeout):
        calls.append(cmd)
        if len(calls) == 1:
            return subprocess.CompletedProcess(
                cmd,
                1,
                "",
                "ERROR: The 'gpt-5.5' model requires a newer version of Codex.",
            )
        out_path = Path(cmd[cmd.index("--output-last-message") + 1])
        out_path.write_text(
            json.dumps(
                {
                    "decision": "save",
                    "confidence": "high",
                    "reason": "test",
                }
            )
        )
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setenv("PAPER_INTAKE_CODEX_FALLBACK_MODEL", "gpt-5.4")
    monkeypatch.setattr(rf.subprocess, "run", fake_run)

    result = rf.classify_with_codex("prompt")

    assert result.backend == "codex"
    assert len(calls) == 2
    assert calls[1][calls[1].index("-m") + 1] == "gpt-5.4"
