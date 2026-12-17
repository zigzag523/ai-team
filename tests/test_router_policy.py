import json
import tempfile
import unittest
from pathlib import Path

from ai_team.router_policy import (
    RouterPolicyError, approved_routes, load_policy, restrict_router_config,
)


class RouterPolicyTests(unittest.TestCase):
    def test_missing_policy_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "missing.json"
            self.assertEqual(load_policy(path)["router_free_routes"], {})
            with self.assertRaises(RouterPolicyError):
                approved_routes("planner", path)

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


if __name__ == "__main__":
    unittest.main()
