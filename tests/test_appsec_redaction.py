"""Offline regression tests for the NIGHT-GPT11 APPSEC findings.

Covers canonical redaction (PEM bodies, URL userinfo, plain token assignments,
encoded variants), audit-log containment/permissions, runtime task redaction,
Project Memory rejection/redaction and service log permissions/redaction.
No live providers, Telegram, network calls or real credentials are used.
"""
from __future__ import annotations

import io
import json
import os
import stat
import contextlib
import tempfile
from pathlib import Path

import pytest

from ai_team.acceptance import _redact as acceptance_redact
from ai_team.project_memory import ProjectMemoryStore, _redact_record
from ai_team.runtime_monitor import RuntimeMonitor
from ai_team.secret_scan import (
    contains_secret_like_text,
    redact,
    redact_exception,
)
from ai_team.service import logs as service_logs, start as service_start
from ai_team.tool_runtime import ToolAudit, ToolRuntimeError
from ai_team.tool_sets import _sanitize_env
from ai_team.notify import Notifier


PEM = (
    "-----BEGIN RSA PRIVATE KEY-----\n"
    "MIIEabcDEF1234567890abcdefghijklmnopqrstuvwxyz\n"
    "-----END RSA PRIVATE KEY-----"
)
URL_SECRET = "https://user:supersecret123@example.com/path?token=abc123def456ghi"
TOKEN_SECRET = "TOKEN=abc123def456ghi789"
SENTINEL = "supersecret123"


def _assert_no_secret(value: object, *secrets: str) -> None:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    for secret in secrets:
        assert secret not in text, text


def test_redact_hides_full_pem_block_body():
    cleaned = redact(PEM)
    _assert_no_secret(cleaned, "MIIEabcDEF1234567890abcdefghijklmnopqrstuvwxyz")
    assert "BEGIN RSA PRIVATE KEY" not in cleaned


def test_redact_hides_url_userinfo_and_query_token():
    cleaned = redact(URL_SECRET)
    _assert_no_secret(cleaned, SENTINEL, "abc123def456ghi")
    assert "https://" in cleaned
    assert "example.com" in cleaned


def test_redact_hides_prefixed_token_and_account_key_assignments():
    for text in (
        "MY_CUSTOM_TOKEN=abcdef1234567890",
        "AZURE_STORAGE_ACCOUNT_KEY=abcdef1234567890",
        "client_secret=abcdef1234567890",
    ):
        cleaned = redact(text)
        _assert_no_secret(cleaned, "abcdef1234567890")


def test_redact_preserves_measurement_keys():
    assert redact("TOKEN_COUNT=42") == "TOKEN_COUNT=42"
    assert redact({"total_tokens": 42}) == {"total_tokens": 42}


def test_redact_hides_short_assignments():
    for text, secret in (
        ("TOKEN=abcd", "abcd"),
        ("MY_CUSTOM_TOKEN=shrt", "shrt"),
        ("client_secret=xyza", "xyza"),
    ):
        cleaned = redact(text)
        assert secret not in cleaned, cleaned


def test_redact_handles_unicode_and_percent_encoded_secrets():
    for text in (
        "\\u0073k-abcdefghijklmnop1234",
        "%73%6b-abcdefghijklmnop1234",
        "%2573%256b-abcdefghijklmnop1234",
    ):
        cleaned = redact(text)
        _assert_no_secret(cleaned, "abcdefghijklmnop1234")
        assert contains_secret_like_text(text)


def test_redact_exception_chain_redacts_every_cause():
    try:
        try:
            raise ValueError("inner TOKEN=abcdef1234567890")
        except ValueError as exc:
            raise RuntimeError("outer sk-abcdefghijklmnop1234") from exc
    except RuntimeError as exc:
        cleaned = redact_exception(exc)
    _assert_no_secret(cleaned, "abcdef1234567890", "sk-abcdefghijklmnop1234")
    assert "RuntimeError" in cleaned and "ValueError" in cleaned


def test_acceptance_redact_uses_canonical_rules():
    for text in (PEM, URL_SECRET, TOKEN_SECRET):
        cleaned = acceptance_redact(text)
        _assert_no_secret(cleaned, "MIIEabcDEF", SENTINEL, "abc123def456ghi")


def test_tool_audit_redacts_all_fields_and_refuses_symlink(tmp_path: Path):
    audit_path = tmp_path / "audit.jsonl"
    audit = ToolAudit(audit_path)
    audit.record({
        "arguments": {"password": "sk-abcdefghijklmnop1234"},
        "note": "TOKEN=abc123def456ghi789",
        "error": "AKIAABCDEFGHIJKLMNOP",
    })
    line = audit_path.read_text(encoding="utf-8")
    _assert_no_secret(line, "sk-abcdefghijklmnop1234",
                      "abc123def456ghi789", "AKIAABCDEFGHIJKLMNOP")
    assert stat.S_IMODE(audit_path.stat().st_mode) == 0o600

    target = tmp_path / "target.txt"
    target.write_text("old\n", encoding="utf-8")
    link = tmp_path / "audit-link.jsonl"
    link.symlink_to(target)
    with pytest.raises(ToolRuntimeError):
        ToolAudit(link).record({"arguments": {"x": 1}})
    assert target.read_text(encoding="utf-8") == "old\n"


def test_tool_audit_tightens_existing_permissive_file(tmp_path: Path):
    audit_path = tmp_path / "audit.jsonl"
    audit_path.write_text('{"ok": true}\n', encoding="utf-8")
    os.chmod(audit_path, 0o644)
    ToolAudit(audit_path).record({"arguments": {"x": 1}})
    assert stat.S_IMODE(audit_path.stat().st_mode) == 0o600


def test_runtime_monitor_snapshot_redacts_active_task_secrets(tmp_path: Path, monkeypatch):
    from ai_team.task_store import TaskStore

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    root = tmp_path / "repo"
    root.mkdir()
    store = TaskStore(root)
    task = store.create(title="demo", request="do a thing",
                        baseline_paths=[], baseline_hashes={})
    task["status"] = "planning"
    task["plan"] = "Implement with sk-abcdefghijklmnop1234 and " + URL_SECRET
    store.save_checkpoint(task, checkpoint=task)

    snapshot = RuntimeMonitor(root / ".ai-team" / "state").snapshot([store.load(task["id"])])
    blob = json.dumps(snapshot, ensure_ascii=False)
    _assert_no_secret(blob, "sk-abcdefghijklmnop1234", SENTINEL, "abc123def456ghi")
    assert "[секрет скрыт]" in snapshot["active_tasks"][0]["plan"]


def test_runtime_monitor_read_workers_redacts_direct_caller(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    root = tmp_path / "repo"
    root.mkdir()
    monitor = RuntimeMonitor(root / ".ai-team" / "state")
    monitor.workers_path.write_text(json.dumps({
        "workers": {
            "cli:0123456789": {
                "pid": os.getpid(),
                "task_id": "0123456789",
                "note": "TOKEN=abc123def456ghi789",
            }
        }
    }), encoding="utf-8")

    workers = monitor.read_workers()
    blob = json.dumps(workers, ensure_ascii=False)
    _assert_no_secret(blob, "abc123def456ghi789")
    assert "[секрет скрыт]" in blob


def test_runtime_monitor_snapshot_redacts_last_error_and_workers(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    root = tmp_path / "repo"
    root.mkdir()
    monitor = RuntimeMonitor(root / ".ai-team" / "state")
    monitor.runtime_path.write_text(json.dumps({
        "state": "running",
        "pid": os.getpid(),
        "last_error": "sk-abcdefghijklmnop1234",
    }), encoding="utf-8")
    monitor.workers_path.write_text(json.dumps({
        "workers": {
            "cli:0123456789": {
                "pid": os.getpid(),
                "task_id": "0123456789",
                "note": "TOKEN=abc123def456ghi789",
            }
        }
    }), encoding="utf-8")

    snapshot = monitor.snapshot([])
    blob = json.dumps(snapshot, ensure_ascii=False)
    _assert_no_secret(blob, "sk-abcdefghijklmnop1234",
                      "abc123def456ghi789")
    assert "[секрет скрыт]" in blob


def test_project_memory_rejects_new_secret_shapes(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    repo = tmp_path / "repo"
    repo.mkdir()
    store = ProjectMemoryStore(repo)
    for content in (TOKEN_SECRET, URL_SECRET):
        with pytest.raises(Exception):
            store.add("verified_facts", content, source="test")


def test_project_memory_redacts_legacy_record_in_transit():
    record = {
        "id": "0123456789abcdef",
        "project_id": "0" * 32,
        "category": "verified_facts",
        "content": URL_SECRET,
        "source": "legacy " + TOKEN_SECRET,
        "status": "approved",
        "confidence": 1.0,
    }
    safe = _redact_record(record)
    _assert_no_secret(safe, SENTINEL, "abc123def456ghi789")


def test_service_start_and_logs_are_private_and_redacted(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import patch

    state = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    repo = tmp_path / "repo"
    repo.mkdir()
    logs = state / "ai-team" / "logs"
    logs.mkdir(parents=True)
    log = logs / "telegram.log"
    log.write_text("old\n", encoding="utf-8")
    os.chmod(log, 0o644)

    def fake_spawn(command, **kwargs):
        return SimpleNamespace(pid=os.getpid())

    with patch.object(service_start.__globals__["subprocess"], "Popen",
                      side_effect=fake_spawn):
        service_start(repo)

    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert stat.S_IMODE(logs.stat().st_mode) == 0o700

    log.write_text(
        PEM + "\n" + URL_SECRET + "\n" + TOKEN_SECRET + "\n" + ("line\n" * 100),
        encoding="utf-8",
    )
    os.chmod(log, 0o644)
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        assert service_logs("telegram", lines=1000) == 0
    output = buffer.getvalue()
    _assert_no_secret(output, "MIIEabcDEF", SENTINEL, "abc123def456ghi789")
    assert output.splitlines()[-1] == "line"


def test_tool_sets_env_sanitizer_keeps_measurements_and_drops_credentials():
    clean = _sanitize_env({
        "AZURE_STORAGE_ACCOUNT_KEY": "superazurekey123456",
        "MY_CUSTOM_TOKEN": "supersecret123456",
        "TOKEN_COUNT": "42",
        "TOTAL_TOKENS": "100",
        "DATABASE_URL": "postgres://user:pass@localhost/db",
        "PLAIN_URL": "postgres://user:pass@localhost/db",
        "PATH": "/usr/bin",
        "RANDOM_VALUE": "prefix sk-abcdefghijklmnop1234 suffix",
        "LEGIT_PATH": "/opt/sk-tools",
    })
    assert "AZURE_STORAGE_ACCOUNT_KEY" not in clean
    assert "MY_CUSTOM_TOKEN" not in clean
    assert clean["TOKEN_COUNT"] == "42"
    assert clean["TOTAL_TOKENS"] == "100"
    assert "DATABASE_URL" not in clean
    assert "PLAIN_URL" not in clean
    assert "RANDOM_VALUE" not in clean
    assert clean["LEGIT_PATH"] == "/opt/sk-tools"
    assert clean["PATH"] == "/usr/bin"


def test_notifier_redacts_outgoing_text():
    seen: list[tuple[str, str]] = []
    notifier = Notifier(Path(tempfile.mkdtemp()),
                       sender=lambda event, text: seen.append((event, text)))
    assert notifier.send("test.event", "error: " + URL_SECRET + " " + TOKEN_SECRET)
    assert len(seen) == 1
    _assert_no_secret(seen[0][1], SENTINEL, "abc123def456ghi789")