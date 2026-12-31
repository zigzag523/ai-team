"""Residual #251: structured values under plural secret keys.

``redact_json_text`` masks JSON *text*, but structured objects handed to
``runtime_monitor.redact`` (and then persisted by ``EventStore.emit``) or
scrubbed by ``acceptance._redact`` could keep a bare value under
``tokens``/``secrets``/``keys``/``credentials``. These tests pin the
structured path and the persistence boundary.

The sentinel is deliberately not token-shaped, so only key-based rules catch
it (scalar patterns cannot).
"""

from __future__ import annotations

import json

import pytest

SECRET = "ZZQPLAINVALUEabcdefghij123456"


def test_runtime_redact_masks_structured_plural_keys():
    from ai_team.runtime_monitor import redact

    out = redact(
        {
            "tokens": [SECRET],
            "api_key": SECRET,
            "nested": {"keys": [SECRET]},
            "container": {"secrets": [SECRET]},
            "count": 1,
        }
    )
    assert SECRET not in json.dumps(out)
    assert out["tokens"] == "[REDACTED]"
    assert out["api_key"] == "[секрет скрыт]"
    assert out["nested"] == {"keys": "[REDACTED]"}
    assert out["container"]["secrets"] in ("[REDACTED]", "[секрет скрыт]")
    assert out["count"] == 1


def test_runtime_redact_masks_scalar_and_container_plural_values():
    from ai_team.runtime_monitor import redact

    out = redact({"tokens": SECRET, "credentials": {"a": SECRET}})
    assert SECRET not in json.dumps(out)
    assert out["tokens"] == "[REDACTED]"
    assert out["credentials"] == "[REDACTED]"


def test_runtime_redact_keeps_measurement_scalars_and_flags():
    from ai_team.runtime_monitor import redact

    payload = {
        "tokens": 123,
        "total_tokens": 456,
        "keys": 0,
        "token_count": 7,
        "token_usage": 5,
        "pid_start_token": 1234,
        "ok": True,
    }
    assert redact(payload) == payload


def test_redact_json_text_keeps_measurement_counters():
    from ai_team.secret_scan import redact_json_text

    benign = json.dumps({
        "tokens": 123,
        "total_tokens": 456,
        "keys": 0,
        "token_count": 7,
        "token_usage": 5,
        "pid_start_token": 1234,
        "ok": True,
    })
    assert redact_json_text(benign) == benign


def test_redact_json_text_masks_nonempty_string_under_measurement_key():
    from ai_team.secret_scan import redact_json_text

    masked = json.dumps({"token_count": "super-secret-value-123"})
    assert "super-secret-value-123" not in redact_json_text(masked)


def test_runtime_event_journal_does_not_persist_plural_secret(tmp_path):
    from ai_team.runtime_monitor import EventStore

    store = EventStore(tmp_path / "runtime")
    store.emit(
        "probe",
        task_id="t1",
        payload={"tokens": [SECRET], "command": "echo hi"},
    )
    raw = (tmp_path / "runtime" / "events.jsonl").read_text(encoding="utf-8")
    assert SECRET not in raw, "plural secret persisted in the runtime journal"
    assert "[REDACTED]" in raw
    # The rest of the event stays usable (not wholesale dropped).
    assert "echo hi" in raw


def test_acceptance_redact_masks_plural_json():
    from ai_team.acceptance import _redact

    out = _redact('{"tokens": ["%s"], "ok": true}' % SECRET)
    assert SECRET not in out
    assert "[REDACTED]" in out


def test_acceptance_redact_benign_json_unchanged():
    from ai_team.acceptance import _redact

    benign = '{"count": 42, "items": ["a", "b"], "note": "plain"}'
    assert _redact(benign) == benign


@pytest.mark.parametrize(
    "text",
    [
        '{"tokens": "%s"}' % SECRET,
        '{"data": {"items": [{"keys": ["%s"]}]}}' % SECRET,
        '{"secrets": ["%s"]}' % SECRET,
    ],
)
def test_acceptance_redact_masks_nested_plural_forms(text):
    from ai_team.acceptance import _redact

    out = _redact(text)
    assert SECRET not in out


@pytest.mark.parametrize(
    "payload",
    [
        {"passwords": [SECRET]},
        {"passphrases": {"a": SECRET}},
        {"api_keys": [SECRET]},
        {"credentials": [SECRET]},
        {"passwords": 12345},
    ],
)
def test_redact_json_text_masks_password_plural_keys(payload):
    from ai_team.secret_scan import redact_json_text

    out = redact_json_text(json.dumps(payload))
    assert SECRET not in out
    assert "12345" not in out  # numeric PIN under passwords is strict


def test_redact_json_text_keeps_counters_under_tokens():
    from ai_team.secret_scan import redact_json_text

    benign = json.dumps({"tokens": 123, "total_tokens": 456, "keys": 0})
    assert redact_json_text(benign) == benign


@pytest.mark.parametrize(
    "text",
    [
        "tokens=%s" % SECRET,
        "passwords = %s" % SECRET,
        'passwords="%s"' % SECRET,
        "api_keys=%s" % SECRET,
        "credentials: %s" % SECRET,
    ],
)
def test_redact_secret_like_text_masks_text_plural_assignments(text):
    from ai_team.secret_scan import redact_secret_like_text

    out = redact_secret_like_text(text)
    assert SECRET not in out


def test_redact_secret_like_text_keeps_counters_in_text():
    from ai_team.secret_scan import redact_secret_like_text

    assert redact_secret_like_text("tokens=123 total_tokens=456") == (
        "tokens=123 total_tokens=456"
    )


def test_acceptance_redact_masks_text_plural_assignments():
    from ai_team.acceptance import _redact

    out = _redact("tokens=%s" % SECRET)
    assert SECRET not in out
    assert "[redacted]" in out or "[REDACTED]" in out


def test_runtime_redact_masks_text_plural_assignment():
    from ai_team.runtime_monitor import redact

    out = redact("tokens=%s" % SECRET)
    assert SECRET not in str(out)


def test_runtime_event_journal_does_not_persist_password_plural(tmp_path):
    from ai_team.runtime_monitor import EventStore

    store = EventStore(tmp_path / "runtime")
    store.emit("probe", task_id="t1", payload={"passwords": [SECRET], "command": "echo hi"})
    raw = (tmp_path / "runtime" / "events.jsonl").read_text(encoding="utf-8")
    assert SECRET not in raw, "password plural persisted in the runtime journal"
    assert "[REDACTED]" in raw or "[секрет скрыт]" in raw


# --- Follow-up to #287: detection must mirror redaction for plural keys ----
#
# ``redact_json_text`` already masked {"passwords": ...} but the text/JSON
# detectors returned False, so the TaskStore/Project Memory/router_patch
# guards accepted and persisted the secret. These tests pin the detector
# and the real TaskStore boundary.

@pytest.mark.parametrize(
    "payload",
    [
        {"passwords": SECRET},
        {"passphrases": SECRET},
        {"passwords": [SECRET]},
        {"passphrases": {"a": SECRET}},
        {"my_passwords": SECRET},
        {"api_passwords": SECRET},
        {"passwords": 123456},
    ],
)
def test_contains_secret_in_payload_detects_password_plural_keys(payload):
    from ai_team.secret_scan import contains_secret_in_payload

    assert contains_secret_in_payload(payload) is True


@pytest.mark.parametrize(
    "text",
    [
        json.dumps({"passwords": SECRET}),
        json.dumps({"passphrases": [SECRET]}),
        'passwords: ["%s"]' % SECRET,
        'passphrases = {"a": "%s"}' % SECRET,
        json.dumps({"passwords": 123456}),
    ],
)
def test_contains_secret_like_text_detects_json_plural_secrets(text):
    from ai_team.secret_scan import contains_secret_like_text

    assert contains_secret_like_text(text) is True


def test_contains_secret_like_text_keeps_counters_and_benign_json():
    from ai_team.secret_scan import contains_secret_like_text

    assert contains_secret_like_text('{"tokens": 123, "total_tokens": 456, "keys": 0}') is False
    assert contains_secret_like_text("tokens=123 total_tokens=456") is False
    assert contains_secret_like_text('{"count": 42, "items": ["a", "b"]}') is False
    assert contains_secret_like_text('{"passwords": []}') is False


def test_task_store_rejects_json_plural_secret(tmp_path):
    from ai_team.task_store import TaskStore, TaskStoreError

    store = TaskStore(tmp_path)
    with pytest.raises(TaskStoreError):
        store.create("probe", json.dumps({"passwords": SECRET}), baseline_paths=[])
    # Control: a counter-shaped JSON document must stay accepted.
    task = store.create("probe-ok", json.dumps({"tokens": 123}), baseline_paths=[])
    assert task["id"]

# --- #298: text assignments of plural keys must be detected, not only masked --
@pytest.mark.parametrize(
    "text",
    [
        "passwords = SECRET",
        "passwords:SECRET",
        'passwords="SECRET"',
        "passwords = 'SECRET'",
        "passphrases: SECRET",
        "passphrases = SECRET",
        "api_keys = SECRET",
        "credentials: SECRET",
        "secrets = SECRET",
        "my_passwords = SECRET",
    ],
)
def test_contains_secret_like_text_detects_text_plural_assignments(text):
    from ai_team.secret_scan import contains_secret_like_text

    assert contains_secret_like_text(text.replace("SECRET", SECRET)) is True


@pytest.mark.parametrize(
    "text",
    ["tokens = 123", "tokens=456", "keys = 0", "credentials = false", "tokens = 1234567890"],
)
def test_contains_secret_like_text_keeps_text_counters(text):
    from ai_team.secret_scan import contains_secret_like_text

    assert contains_secret_like_text(text) is False


@pytest.mark.parametrize("payload", ["passphrases: " + SECRET, "credentials = " + SECRET])
def test_task_store_rejects_text_plural_secret(tmp_path, monkeypatch, payload):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    from ai_team.task_store import TaskStore, TaskStoreError

    store = TaskStore(tmp_path)
    with pytest.raises(TaskStoreError):
        store.create("probe", payload, baseline_paths=[])


def test_telegram_redactor_does_not_leak_text_plural_secret():
    from ai_team.telegram_controller import _redact_secrets

    out = _redact_secrets("Ошибка провайдера: passphrases: " + SECRET)
    assert SECRET not in out


# --- #303: short values under password-shaped plural keys (strict) -----------
#
# ``_PLURAL_VALUE`` required >= 8 chars, so a PIN/short passphrase under
# "passwords"/"passphrases" was neither detected nor redacted, while the
# same text under counter keys ("tokens = 123") must stay untouched.

SHORT_PASSWORD_TEXTS = [
    "passphrases: hunter2",
    "passwords = 1234",
    "passphrases = 'hunter2'",
    'passphrases: "hunter2"',
    "my_passwords = hunter2",
    "api_passwords = hunter2",
]


@pytest.mark.parametrize("text", SHORT_PASSWORD_TEXTS)
def test_contains_secret_like_text_detects_short_password_plural_values(text):
    from ai_team.secret_scan import contains_secret_like_text

    assert contains_secret_like_text(text) is True


@pytest.mark.parametrize("text", SHORT_PASSWORD_TEXTS)
def test_redact_secret_like_text_masks_short_password_plural_values(text):
    from ai_team.secret_scan import redact_secret_like_text

    out = redact_secret_like_text(text)
    assert "hunter2" not in out
    assert "1234" not in out
    assert "[redacted]" in out or "[REDACTED]" in out


@pytest.mark.parametrize(
    "text",
    [
        "tokens = 123",
        "keys = 0",
        "credentials = false",
        "passphrases: []",
        "passphrases = ''",
        'passphrases = ""',
    ],
)
def test_contains_secret_like_text_keeps_counters_and_empty_containers(text):
    from ai_team.secret_scan import contains_secret_like_text

    assert contains_secret_like_text(text) is False


def test_task_store_rejects_short_password_plural_text(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    from ai_team.task_store import TaskStore, TaskStoreError

    store = TaskStore(tmp_path)
    with pytest.raises(TaskStoreError):
        store.create("probe", "passphrases: hunter2", baseline_paths=[])
    with pytest.raises(TaskStoreError):
        store.create("probe-ok", "passwords = 1234", baseline_paths=[])


# --- #305: a counter must not swallow the next assignment under plural keys --
#
# "keys = 0 and secrets = 5" / "tokens = 123 total_tokens = 456" were read as
# one multi-word value and masked the counter ("keys = [redacted] = 5").
# A literal counter value must stop before "and/or" and before a following
# assignment (even with spaces around '='), and the next assignment must stay
# visible to the plural pass. Strict keys keep the whole value, so
# "passwords = hunter2 and walk" is still one redacted secret.

COUNTER_FOLLOWUP_TEXTS = [
    "keys = 0 and secrets = 5",
    "keys = 0 secrets = 5",
    "tokens = 123 total_tokens = 456",
    "tokens = 123 and total_tokens = 456",
    "secrets = 5 and keys = 0",
    "keys = 0 and other_counter = 7",
]


@pytest.mark.parametrize("text", COUNTER_FOLLOWUP_TEXTS)
def test_contains_secret_like_text_keeps_counters_before_following_assignment(text):
    from ai_team.secret_scan import contains_secret_like_text

    assert contains_secret_like_text(text) is False


@pytest.mark.parametrize("text", COUNTER_FOLLOWUP_TEXTS)
def test_redact_secret_like_text_keeps_counters_before_following_assignment(text):
    from ai_team.secret_scan import redact_secret_like_text

    assert redact_secret_like_text(text) == text


def test_redact_secret_like_text_keeps_strict_plural_with_conjunction():
    from ai_team.secret_scan import redact_secret_like_text

    out = redact_secret_like_text("passwords = hunter2 and walk")
    assert "hunter2" not in out
    assert "[redacted]" in out


@pytest.mark.parametrize("text", ["passwords = 1234 and walk", "passwords = true and walk"])
def test_redact_secret_like_text_keeps_strict_numeric_plural_with_conjunction(text):
    # The literal counter shortcut must not truncate a strict value at a
    # conjunction that does not start another assignment (no leak of "walk").
    from ai_team.secret_scan import redact_secret_like_text

    out = redact_secret_like_text(text)
    assert "walk" not in out
    assert "[redacted]" in out
