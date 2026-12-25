import json
import tempfile
import unittest
from pathlib import Path

from ai_team.router_policy import (
    RouterPolicyError, approved_paid_route, approved_routes, load_policy, restrict_router_config,
)


class RouterPolicyTests(unittest.TestCase):
    def test_missing_policy_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "missing.json"
            self.assertEqual(load_policy(path)["router_free_routes"], {})
            self.assertEqual(load_policy(path)["router_paid_routes"], {})
            with self.assertRaises(RouterPolicyError):
                approved_routes("planner", path)
            with self.assertRaises(RouterPolicyError):
                approved_paid_route("planner", path)

    def test_loads_and_deduplicates_explicit_pairs(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "policy.json"
            path.write_text(json.dumps({
                "schema_version": 1,
                "router_free_routes": {"planner": [
                    {"provider": "gemini", "model": "flash-free"},
                    {"provider": "gemini", "model": "flash-free"},
                    {"provider": "", "model": "ignored"},
                ]},
            }), encoding="utf-8")
            routes = approved_routes("planner", path)
            self.assertEqual(routes, [{"provider": "gemini", "model": "flash-free"}])

    def test_automatic_free_policy_rejects_non_gemini_and_openrouter_providers(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "policy.json"
            for provider in ("tookenclub", "groq", "cerebras", "mistral"):
                path.write_text(json.dumps({
                    "schema_version": 1,
                    "router_free_routes": {"planner": [
                        {"provider": provider, "model": "model-with-key"},
                    ]},
                }), encoding="utf-8")
                with self.subTest(provider=provider), self.assertRaises(RouterPolicyError):
                    load_policy(path)

    def test_allowlist_itself_cannot_authorize_non_free_provider(self):
        config = {"roles": {"planner": [
            {"provider": "groq", "model": "has-api-key"},
        ]}, "limits": {"max_output_tokens": 1000}}
        with self.assertRaises(RouterPolicyError):
            restrict_router_config(config, "planner", [
                {"provider": "groq", "model": "has-api-key"},
            ])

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
            {"provider": "gemini", "model": "free-review"},
            {"provider": "openrouter", "model": "paid-review"},
        ]}, "limits": {"max_output_tokens": 1000}}
        result = restrict_router_config(config, "reviewer", [
            {"provider": "gemini", "model": "free-review"},
        ])
        self.assertEqual(len(result["roles"]["reviewer"]), 1)
        self.assertEqual(len(config["roles"]["reviewer"]), 2)
        with self.assertRaises(RouterPolicyError):
            restrict_router_config(config, "reviewer", [{"provider": "gemini", "model": "other"}])


    def test_paid_route_is_separate_and_only_tooken_club_is_allowed(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "policy.json"
            path.write_text(json.dumps({
                "schema_version": 1,
                "router_free_routes": {"planner": [
                    {"provider": "gemini", "model": "flash-free"},
                ]},
                "router_paid_routes": {"planner": [
                    {"provider": "tookenclub", "model": "gpt-5.5"},
                ]},
            }), encoding="utf-8")
            self.assertEqual(
                approved_routes("planner", path),
                [{"provider": "gemini", "model": "flash-free"}],
            )
            self.assertEqual(
                approved_paid_route("planner", path),
                {"provider": "tookenclub", "model": "gpt-5.5"},
            )

    def test_paid_route_rejects_other_providers_and_multiple_models(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "policy.json"
            path.write_text(json.dumps({
                "schema_version": 1,
                "router_paid_routes": {"planner": [
                    {"provider": "openrouter", "model": "some-paid-model"},
                ]},
            }), encoding="utf-8")
            with self.assertRaises(RouterPolicyError):
                approved_paid_route("planner", path)

            path.write_text(json.dumps({
                "schema_version": 1,
                "router_paid_routes": {"planner": [
                    {"provider": "tookenclub", "model": "gpt-5.5"},
                    {"provider": "tookenclub", "model": "claude-opus"},
                ]},
            }), encoding="utf-8")
            with self.assertRaises(RouterPolicyError):
                approved_paid_route("planner", path)

    def test_paid_route_is_rejected_for_coder_role(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "policy.json"
            path.write_text(json.dumps({
                "schema_version": 1,
                "router_paid_routes": {"coder": [
                    {"provider": "tookenclub", "model": "gpt-5.5"},
                ]},
            }), encoding="utf-8")
            with self.assertRaises(RouterPolicyError):
                load_policy(path)



if __name__ == "__main__":
    unittest.main()
