import json
import tempfile
import unittest
from pathlib import Path

from ai_team.router_policy import RouterPolicyError, approved_routes, load_policy, restrict_router_config


class RouterPolicyTests(unittest.TestCase):
    def test_missing_policy_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "missing.json"
            self.assertEqual(load_policy(path)["router_free_routes"], {})
            with self.assertRaises(RouterPolicyError):
                approved_routes("planner", path)

    def test_exact_confirmed_free_pairs_are_accepted_and_deduplicated(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "policy.json"
            path.write_text(json.dumps({
                "schema_version": 1,
                "router_free_routes": {"planner": [
                    {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
                    {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
                    {"provider": "openrouter", "model": "openrouter/free"},
                    {"provider": "openrouter", "model": "vendor/model:free"},
                ]},
            }), encoding="utf-8")
            routes = approved_routes("planner", path)
            self.assertEqual(len(routes), 3)
            self.assertEqual(routes[0], {"provider": "gemini", "model": "gemini-3.5-flash-lite"})
            self.assertEqual(routes[1], {"provider": "openrouter", "model": "openrouter/free"})

    def test_unconfirmed_provider_or_model_is_rejected(self):
        bad_pairs = [
            ("gemini", "gemini-3.1-pro"),
            ("openrouter", "vendor/model"),
            ("groq", "fast"),
            ("cerebras", "instruct"),
        ]
        for provider, model in bad_pairs:
            with self.subTest(provider=provider, model=model), tempfile.TemporaryDirectory() as td:
                path = Path(td) / "policy.json"
                path.write_text(json.dumps({
                    "schema_version": 1,
                    "router_free_routes": {"planner": [{"provider": provider, "model": model}]},
                }), encoding="utf-8")
                with self.assertRaises(RouterPolicyError):
                    load_policy(path)

    def test_unsupported_policy_fields_are_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "policy.json"
            path.write_text(json.dumps({
                "schema_version": 1,
                "router_free_routes": {},
                "unsupported_policy_field": {},
            }), encoding="utf-8")
            with self.assertRaises(RouterPolicyError):
                load_policy(path)

    def test_rejects_symlink_policy(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            real = root / "real.json"
            real.write_text('{"schema_version":1}', encoding="utf-8")
            alias = root / "alias.json"
            alias.symlink_to(real)
            with self.assertRaises(RouterPolicyError):
                load_policy(alias)

    def test_only_exact_allowlisted_routes_survive(self):
        config = {"roles": {"reviewer": [
            {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
            {"provider": "openrouter", "model": "some-paid-model"},
        ]}, "limits": {"max_output_tokens": 1000}}
        result = restrict_router_config(config, "reviewer", [
            {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
        ])
        self.assertEqual(result["roles"]["reviewer"], [
            {"provider": "gemini", "model": "gemini-3.5-flash-lite"}
        ])
        self.assertEqual(len(config["roles"]["reviewer"]), 2)
        with self.assertRaises(RouterPolicyError):
            restrict_router_config(config, "reviewer", [
                {"provider": "openrouter", "model": "some-paid-model"}
            ])


if __name__ == "__main__":
    unittest.main()
