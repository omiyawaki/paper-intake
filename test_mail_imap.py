"""Tests for mail_imap.py environment-variable overrides and password file."""
from __future__ import annotations

import os
import tempfile
from unittest.mock import MagicMock, patch

import mail_imap


def test_default_config_values():
    """Verify iCloud defaults are preserved when env vars are unset."""
    with patch.dict(os.environ, {}, clear=False):
        # Force reload of module-level config by re-importing
        import importlib
        importlib.reload(mail_imap)
        
        assert mail_imap.IMAP_HOST == 'imap.mail.me.com'
        assert mail_imap.IMAP_PORT == 993
        assert mail_imap.IMAP_USER == 'omiyawaki@icloud.com'
        assert mail_imap.TRASH_FOLDER == 'Deleted Messages'
        assert mail_imap.SCAN_FOLDERS == ('INBOX', 'Junk')
        assert mail_imap.KEYCHAIN_SERVICE == 'paper_intake.imap'


def test_env_override_all_config():
    """Verify all env vars override defaults correctly."""
    env = {
        'PAPER_INTAKE_IMAP_HOST': 'imap.gmail.com',
        'PAPER_INTAKE_IMAP_PORT': '993',
        'PAPER_INTAKE_IMAP_USER': 'contact.omiyawaki@gmail.com',
        'PAPER_INTAKE_IMAP_TRASH': '[Gmail]/Trash',
        'PAPER_INTAKE_IMAP_FOLDERS': 'INBOX,[Gmail]/Spam',
        'PAPER_INTAKE_IMAP_KEYCHAIN_SERVICE': 'paper_intake.gmail',
    }
    with patch.dict(os.environ, env, clear=False):
        import importlib
        importlib.reload(mail_imap)
        
        assert mail_imap.IMAP_HOST == 'imap.gmail.com'
        assert mail_imap.IMAP_PORT == 993
        assert mail_imap.IMAP_USER == 'contact.omiyawaki@gmail.com'
        assert mail_imap.TRASH_FOLDER == '[Gmail]/Trash'
        assert mail_imap.SCAN_FOLDERS == ('INBOX', '[Gmail]/Spam')
        assert mail_imap.KEYCHAIN_SERVICE == 'paper_intake.gmail'


def test_password_file_read(tmp_path, monkeypatch):
    """Verify password file is read correctly when PAPER_INTAKE_IMAP_PASSWORD_FILE is set."""
    password_file = tmp_path / "test_password.txt"
    password_file.write_text("test-app-password-1234\n")
    password_file.chmod(0o600)
    
    monkeypatch.setenv('PAPER_INTAKE_IMAP_PASSWORD_FILE', str(password_file))
    
    password = mail_imap._get_app_password()
    assert password == "test-app-password-1234"


def test_password_file_strips_whitespace(tmp_path, monkeypatch):
    """Verify password file content is stripped of leading/trailing whitespace."""
    password_file = tmp_path / "test_password.txt"
    password_file.write_text("  test-password-with-spaces  \n")
    password_file.chmod(0o600)
    
    monkeypatch.setenv('PAPER_INTAKE_IMAP_PASSWORD_FILE', str(password_file))
    
    password = mail_imap._get_app_password()
    assert password == "test-password-with-spaces"


def test_password_file_empty_raises(tmp_path, monkeypatch):
    """Verify empty password file raises RuntimeError."""
    password_file = tmp_path / "empty_password.txt"
    password_file.write_text("")
    password_file.chmod(0o600)
    
    monkeypatch.setenv('PAPER_INTAKE_IMAP_PASSWORD_FILE', str(password_file))
    
    try:
        mail_imap._get_app_password()
        assert False, "Expected RuntimeError for empty password file"
    except RuntimeError as e:
        assert "empty or unreadable" in str(e)


def test_password_file_missing_raises(monkeypatch):
    """Verify missing password file raises RuntimeError."""
    monkeypatch.setenv('PAPER_INTAKE_IMAP_PASSWORD_FILE', '/nonexistent/password.txt')
    
    try:
        mail_imap._get_app_password()
        assert False, "Expected RuntimeError for missing password file"
    except RuntimeError as e:
        assert "Cannot read password file" in str(e)


def test_keychain_fallback_when_no_password_file(monkeypatch):
    """Verify Keychain lookup is used when PASSWORD_FILE is unset."""
    # Ensure PASSWORD_FILE is not set
    monkeypatch.delenv('PAPER_INTAKE_IMAP_PASSWORD_FILE', raising=False)
    
    # Mock subprocess.run to simulate Keychain lookup
    mock_run_result = MagicMock()
    mock_run_result.returncode = 0
    mock_run_result.stdout = "keychain-password-xyz\n"
    
    with patch('subprocess.run', return_value=mock_run_result) as mock_run:
        password = mail_imap._get_app_password()
        assert password == "keychain-password-xyz"
        
        # Verify security command was called
        mock_run.assert_called_once()
        call_args = mock_run.call_args[0][0]
        assert call_args[0] == 'security'
        assert 'find-generic-password' in call_args


def test_keychain_failure_raises(monkeypatch):
    """Verify Keychain lookup failure raises RuntimeError."""
    monkeypatch.delenv('PAPER_INTAKE_IMAP_PASSWORD_FILE', raising=False)
    
    mock_run_result = MagicMock()
    mock_run_result.returncode = 1
    mock_run_result.stdout = ""
    
    with patch('subprocess.run', return_value=mock_run_result):
        try:
            mail_imap._get_app_password()
            assert False, "Expected RuntimeError for Keychain failure"
        except RuntimeError as e:
            assert "not found in Keychain" in str(e)


def test_scan_folders_single_value(monkeypatch):
    """Verify SCAN_FOLDERS handles single folder correctly."""
    monkeypatch.setenv('PAPER_INTAKE_IMAP_FOLDERS', 'INBOX')
    
    import importlib
    importlib.reload(mail_imap)
    
    assert mail_imap.SCAN_FOLDERS == ('INBOX',)


def test_scan_folders_whitespace_preserved(monkeypatch):
    """Verify SCAN_FOLDERS preserves folder names with brackets and spaces."""
    monkeypatch.setenv('PAPER_INTAKE_IMAP_FOLDERS', 'INBOX,[Gmail]/Spam,[Gmail]/Trash')
    
    import importlib
    importlib.reload(mail_imap)
    
    assert mail_imap.SCAN_FOLDERS == ('INBOX', '[Gmail]/Spam', '[Gmail]/Trash')


def test_imap_port_int_conversion(monkeypatch):
    """Verify IMAP_PORT is converted to int from env var string."""
    monkeypatch.setenv('PAPER_INTAKE_IMAP_PORT', '9999')
    
    import importlib
    importlib.reload(mail_imap)
    
    assert mail_imap.IMAP_PORT == 9999
    assert isinstance(mail_imap.IMAP_PORT, int)
