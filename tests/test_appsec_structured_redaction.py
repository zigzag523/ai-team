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