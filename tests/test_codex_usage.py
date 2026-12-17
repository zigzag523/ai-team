import json
import os
import unittest
from unittest.mock import patch

from ai_team.codex_usage import (
    CodexUsage, UsageWindow, format_usage, parse_usage_result,
    quota_decision, read_codex_usage,
)


class _FakeInput:
    def __init__(self):
        self.data = bytearray()
        self.closed = False

    def write(self, value):
        self.data.extend(value)
        return len(value)

    def flush(self):
        return None

    def close(self):
        self.closed = True


class _FakeProcess:
    def __init__(self, lines):
        read_fd, write_fd = os.pipe()
        os.write(write_fd, b"".join((json.dumps(line) + "\n").encode() for line in lines))
        os.close(write_fd)
        self.stdin = _FakeInput()
        self.stdout = os.fdopen(read_fd, "rb", buffering=0)
        self.terminated = False

    def poll(self):
        return 0 if self.terminated else None

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.terminated = True


class CodexUsageTests(unittest.TestCase):
    def test_parse_multi_window_snapshot(self):
        usage = parse_usage_result({
            "ordinaryUsageAllowed": True,
            "rateLimitsByLimitId": {
                "codex": {
                    "limitName": "codex",
                    "primary": {"usedPercent": 42, "resetsAt": 1800000000},
                    "secondary": {"usedPercent": 81, "resetsAt": 1800100000},
                }
            },
        })
        self.assertTrue(usage.available)
        self.assertEqual([w.used_percent for w in usage.windows], [42.0, 81.0])
        self.assertEqual(usage.windows[0].resets_at, 1800000000)

    def test_quota_gate_pauses_when_any_window_has_less_than_20_percent(self):
        usage = CodexUsage(True, (
            UsageWindow("codex", "5h", 20, 1800000000),
            UsageWindow("codex", "weekly", 80, 1800100000),
        ), True, "", "chatgpt")
        allowed, reason = quota_decision(usage, 20)
        self.assertFalse(allowed)
        self.assertIn("weekly", reason)

    def test_unknown_usage_fails_closed(self):
        allowed, reason = quota_decision(CodexUsage(False, reason="unavailable"))
        self.assertFalse(allowed)
        self.assertIn("unavailable", reason)

    def test_usage_allowed_false_blocks_even_with_headroom(self):
        usage = CodexUsage(True, (UsageWindow("codex", "5h", 10, None),), False, "", "chatgpt")
        self.assertFalse(quota_decision(usage)[0])

    def test_app_server_usage_read_uses_supported_rpcs_and_does_not_run_inference(self):
        config = {
            "model_provider": None,
            "model_providers": {},
            "openai_base_url": None,
            "chatgpt_base_url": "https://chatgpt.com/backend-api/",
        }
        responses = [
            {"id": 1, "result": {"userAgent": "test"}},
            {"id": 2, "result": {"account": {"type": "chatgpt", "email": "must-not-be-retained@example.com"}}},
            {"id": 3, "result": {"config": config, "origins": {}}},
            {"id": 4, "result": {"providerId": "openai", "providerName": "OpenAI", "required": False, "status": None}},
            {"id": 5, "result": {
                "ordinaryUsageAllowed": True,
                "rateLimits": {
                    "limitId": "codex", "limitName": "codex",
                    "primary": {"usedPercent": 12, "resetsAt": 1800000000},
                },
            }},
        ]
        process = _FakeProcess(responses)
        def fake_popen(command, **kwargs):
            self.assertEqual(command[-1], "app-server")
            self.assertEqual(kwargs.get("stderr"), -3)  # subprocess.DEVNULL
            return process
        with patch("ai_team.codex_usage.shutil.which", return_value="/usr/bin/codex"), \
             patch("ai_team.codex_usage.os.path.isfile", return_value=True):
            usage = read_codex_usage("codex", popen=fake_popen)
        self.assertTrue(usage.available)
        self.assertEqual(usage.windows[0].used_percent, 12)
        self.assertEqual(usage.auth_type, "chatgpt")
        self.assertNotIn("must-not-be-retained", repr(usage))
        sent = bytes(process.stdin.data)
        self.assertIn(b'"method":"initialize"', sent)
        self.assertIn(b'"explicitGatewayOauth":true', sent)
        self.assertIn(b'"method":"account/read"', sent)
        self.assertIn(b'"method":"config/read"', sent)
        self.assertIn(b'"method":"account/gatewayOAuth/read"', sent)
        self.assertIn(b'"method":"account/rateLimits/read"', sent)
        self.assertNotIn(b'modelProvider/list', sent)
        self.assertNotIn(b'"method":"turn/start"', sent)
        self.assertTrue(process.stdin.closed)
        self.assertTrue(process.terminated)

    def test_custom_selected_provider_is_rejected_before_quota_read(self):
        process = _FakeProcess([
            {"id": 1, "result": {}},
            {"id": 2, "result": {"account": {"type": "chatgpt"}}},
            {"id": 3, "result": {"config": {
                "model_provider": "my_gateway",
                "openai_base_url": None,
                "chatgpt_base_url": "https://chatgpt.com/backend-api/",
            }}},
        ])
        with patch("ai_team.codex_usage.shutil.which", return_value="/usr/bin/codex"), \
             patch("ai_team.codex_usage.os.path.isfile", return_value=True):
            from ai_team.codex_usage import CodexUsageError
            with self.assertRaisesRegex(CodexUsageError, "не встроенный провайдер"):
                read_codex_usage("codex", popen=lambda *a, **k: process)
        self.assertNotIn(b'"method":"account/rateLimits/read"', bytes(process.stdin.data))

    def test_gateway_provider_mismatch_is_rejected(self):
        process = _FakeProcess([
            {"id": 1, "result": {}},
            {"id": 2, "result": {"account": {"type": "chatgpt"}}},
            {"id": 3, "result": {"config": {
                "model_provider": None,
                "openai_base_url": None,
                "chatgpt_base_url": "https://chatgpt.com/backend-api/",
            }}},
            {"id": 4, "result": {"providerId": "my_gateway", "required": True}},
        ])
        with patch("ai_team.codex_usage.shutil.which", return_value="/usr/bin/codex"), \
             patch("ai_team.codex_usage.os.path.isfile", return_value=True):
            from ai_team.codex_usage import CodexUsageError
            with self.assertRaisesRegex(CodexUsageError, "провайдер Codex не подтверждён"):
                read_codex_usage("codex", popen=lambda *a, **k: process)
        self.assertNotIn(b'"method":"account/rateLimits/read"', bytes(process.stdin.data))

    def test_openai_endpoint_override_is_rejected(self):
        process = _FakeProcess([
            {"id": 1, "result": {}},
            {"id": 2, "result": {"account": {"type": "chatgpt"}}},
            {"id": 3, "result": {"config": {
                "model_provider": None,
                "openai_base_url": "https://custom.example/v1",
                "chatgpt_base_url": "https://chatgpt.com/backend-api/",
            }}},
        ])
        with patch("ai_team.codex_usage.shutil.which", return_value="/usr/bin/codex"), \
             patch("ai_team.codex_usage.os.path.isfile", return_value=True):
            from ai_team.codex_usage import CodexUsageError
            with self.assertRaisesRegex(CodexUsageError, "openai_base_url"):
                read_codex_usage("codex", popen=lambda *a, **k: process)
        self.assertNotIn(b'"method":"account/rateLimits/read"', bytes(process.stdin.data))

    def test_non_default_chatgpt_endpoint_is_rejected(self):
        process = _FakeProcess([
            {"id": 1, "result": {}},
            {"id": 2, "result": {"account": {"type": "chatgpt"}}},
            {"id": 3, "result": {"config": {
                "model_provider": None,
                "openai_base_url": None,
                "chatgpt_base_url": "https://proxy.example/backend-api/",
            }}},
        ])
        with patch("ai_team.codex_usage.shutil.which", return_value="/usr/bin/codex"), \
             patch("ai_team.codex_usage.os.path.isfile", return_value=True):
            from ai_team.codex_usage import CodexUsageError
            with self.assertRaisesRegex(CodexUsageError, "нестандартный chatgpt_base_url"):
                read_codex_usage("codex", popen=lambda *a, **k: process)
        self.assertNotIn(b'"method":"account/rateLimits/read"', bytes(process.stdin.data))

    def test_missing_endpoint_fields_fail_closed(self):
        process = _FakeProcess([
            {"id": 1, "result": {}},
            {"id": 2, "result": {"account": {"type": "chatgpt"}}},
            {"id": 3, "result": {"config": {"model_provider": None}}},
        ])
        with patch("ai_team.codex_usage.shutil.which", return_value="/usr/bin/codex"), \
             patch("ai_team.codex_usage.os.path.isfile", return_value=True):
            from ai_team.codex_usage import CodexUsageError
            with self.assertRaisesRegex(CodexUsageError, "endpoint-настройки"):
                read_codex_usage("codex", popen=lambda *a, **k: process)

    def test_api_key_authentication_is_rejected(self):
        process = _FakeProcess([
            {"id": 1, "result": {"userAgent": "test"}},
            {"id": 2, "result": {"account": {"type": "apiKey"}}},
        ])
        def fake_popen(command, **kwargs):
            return process
        with patch("ai_team.codex_usage.shutil.which", return_value="/usr/bin/codex"), \
             patch("ai_team.codex_usage.os.path.isfile", return_value=True):
            from ai_team.codex_usage import CodexUsageError
            with self.assertRaisesRegex(CodexUsageError, "API-key"):
                read_codex_usage("codex", popen=fake_popen)
        self.assertTrue(process.terminated)

    def test_quota_decision_rejects_unknown_auth_mode(self):
        usage = CodexUsage(True, (UsageWindow("codex", "5h", 10, None),), True)
        self.assertFalse(quota_decision(usage)[0])

    def test_format_usage_contains_percentages_only(self):
        usage = CodexUsage(True, (UsageWindow("codex", "5h", 75, None),), True, "", "chatgpt")
        rendered = format_usage(usage)
        self.assertIn("осталось 25%", rendered)
        self.assertNotIn("token", rendered.lower())


if __name__ == "__main__":
    unittest.main()
