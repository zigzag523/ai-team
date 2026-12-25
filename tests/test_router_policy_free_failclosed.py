import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_team.provider_platform import ProviderRegistry
from ai_team.router_policy import RouterPolicyError, approved_routes_for_role


class FreePolicyFailClosedTests(unittest.TestCase):
    """#168: a missing/corrupt/invalid free policy must not fall back to paid.

    ``approved_routes_for_role`` has no path parameter, so the policy is
    injected through ``$XDG_CONFIG_HOME/ai-team/ai-team-policy.json`` (the
    mechanism requested by planner-qa). The paid provider catalogue is written
    to the same ``$XDG_CONFIG_HOME/ai-team/providers.json`` path that
    ``approved_paid_routes`` reads by default, so no live/paid/Telegram calls
    are involved.
    """

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config_home = self.root / "config"
        self.ai_team_dir = self.config_home / "ai-team"
        self.policy_path = self.ai_team_dir / "ai-team-policy.json"
        self.catalog_path = self.ai_team_dir / "providers.json"
        self.env = patch.dict(
            os.environ,
            {
                "XDG_CONFIG_HOME": str(self.config_home),
                "XDG_STATE_HOME": str(self.root / "state"),
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.ai_team_dir.mkdir(parents=True, exist_ok=True)
        self.config = {
            "roles": {"planner": [{"provider": "paid-role-api", "model": "model-a"}]},
            "paid_roles": ["planner"],
        }

    def _write_policy(self, payload):
        self.policy_path.write_text(json.dumps(payload), encoding="utf-8")

    def _add_paid_provider(self):
        registry = ProviderRegistry(
            catalog_path=self.catalog_path,
            keys={"PAID_ROLE_API_KEY": "synthetic-key-not-used"},
            load_entry_points=False,
        )
        registry.add_provider(
            "paid-role-api",
            "Paid Role API",
            base_url="https://paid-role.example/v1",
            api_key_env="PAID_ROLE_API_KEY",
            billing_type="paid",
            allow_paid=True,
        )
        registry.add_model(
            "paid-role-api",
            "model-a",
            display_name="Model A",
            capabilities=("chat",),
            context_window=8192,
            max_output_tokens=1024,
        )

    def test_missing_policy_fails_closed_without_paid_fallback(self):
        self._add_paid_provider()
        # No ai-team-policy.json at all: absence is not a valid empty policy.
        with self.assertRaises(RouterPolicyError):
            approved_routes_for_role("planner", self.config)

    def test_corrupt_legacy_field_fails_closed_without_paid_fallback(self):
        self._add_paid_provider()
        self._write_policy({
            "schema_version": 1,
            "router_free_routes": {},
            "router_paid_routes": {"planner": [{"provider": "paid-role-api", "model": "model-a"}]},
        })
        with self.assertRaises(RouterPolicyError):
            approved_routes_for_role("planner", self.config)

    def test_corrupt_json_fails_closed_without_paid_fallback(self):
        self._add_paid_provider()
        self.policy_path.write_text("{not-json", encoding="utf-8")
        with self.assertRaises(RouterPolicyError):
            approved_routes_for_role("planner", self.config)

    def test_bad_schema_fails_closed_without_paid_fallback(self):
        self._add_paid_provider()
        self._write_policy({
            "schema_version": 2,
            "router_free_routes": {},
        })
        with self.assertRaises(RouterPolicyError):
            approved_routes_for_role("planner", self.config)

    def test_invalid_free_pair_fails_closed_without_paid_fallback(self):
        self._add_paid_provider()
        self._write_policy({
            "schema_version": 1,
            "router_free_routes": {
                "planner": [{"provider": "gemini", "model": "gemini-3.1-pro"}],
            },
        })
        with self.assertRaises(RouterPolicyError):
            approved_routes_for_role("planner", self.config)

    def test_valid_empty_free_policy_falls_back_to_paid(self):
        self._add_paid_provider()
        self._write_policy({"schema_version": 1, "router_free_routes": {}})
        routes = approved_routes_for_role("planner", self.config)
        self.assertEqual(routes, [{"provider": "paid-role-api", "model": "model-a"}])

    def test_valid_empty_free_policy_non_paid_role_fails_closed(self):
        self._add_paid_provider()
        self._write_policy({"schema_version": 1, "router_free_routes": {}})
        config = {
            "roles": {"coder": [{"provider": "paid-role-api", "model": "model-a"}]},
            "paid_roles": [],
        }
        with self.assertRaises(RouterPolicyError):
            approved_routes_for_role("coder", config)

    def test_valid_free_plus_paid_union_without_duplicates(self):
        self._add_paid_provider()
        self._write_policy({
            "schema_version": 1,
            "router_free_routes": {
                "planner": [
                    {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
                    {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
                ],
            },
        })
        routes = approved_routes_for_role("planner", self.config)
        self.assertEqual(
            routes,
            [
                {"provider": "gemini", "model": "gemini-3.5-flash-lite"},
                {"provider": "paid-role-api", "model": "model-a"},
            ],
        )

    def test_valid_free_only_returns_free_only(self):
        self._write_policy({
            "schema_version": 1,
            "router_free_routes": {
                "planner": [{"provider": "gemini", "model": "gemini-3.5-flash-lite"}],
            },
        })
        config = {
            "roles": {"planner": [{"provider": "gemini", "model": "gemini-3.5-flash-lite"}]},
            "paid_roles": [],
        }
        routes = approved_routes_for_role("planner", config)
        self.assertEqual(routes, [{"provider": "gemini", "model": "gemini-3.5-flash-lite"}])

    def test_policy_removed_between_exists_and_read_fails_closed(self):
        # Regression for the TOCTOU window: the strict loader must not fall
        # back to an empty policy (and then paid routes) if the file vanishes
        # between the existence check and the read.
        self._add_paid_provider()
        self._write_policy({"schema_version": 1, "router_free_routes": {}})
        real_exists = Path.exists

        def exists_then_remove(self_path):
            result = real_exists(self_path)
            if self_path == self.policy_path:
                self.policy_path.unlink(missing_ok=True)
            return result

        with patch.object(Path, "exists", exists_then_remove):
            with self.assertRaises(RouterPolicyError):
                approved_routes_for_role("planner", self.config)


if __name__ == "__main__":
    unittest.main()