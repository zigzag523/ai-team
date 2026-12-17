from __future__ import annotations

import importlib.util
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("llm_router_tooken_test", ROOT / "llm_router.py")
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class _Response:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size=-1):
        return self.payload


class TestTookenClubProvider(unittest.TestCase):
    def test_tooken_club_is_the_only_tokenclub_provider(self):
        self.assertEqual(MODULE.PROVIDERS["tookenclub"]["base"], "https://tooken.club/v1")
        self.assertEqual(MODULE.PROVIDERS["tookenclub"]["key"], "TOOKENCLUB_API_KEY")
        self.assertEqual(MODULE.PROVIDERS["tookenclub"]["kind"], "openai")
        self.assertNotIn("tokenclub", MODULE.PROVIDERS)
        self.assertIn("TOOKENCLUB_API_KEY", MODULE.KEY_NAMES)
        self.assertNotIn("TOKENCLUB_API_KEY", MODULE.KEY_NAMES)

    def test_set_primary_moves_selected_route_to_front_and_preserves_fallbacks(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "router.json"
            cfg = MODULE.default_config()
            cfg["roles"]["planner"] = [
                {"provider": "gemini", "model": "flash-a"},
                {"provider": "openrouter", "model": "openrouter/free"},
            ]
            MODULE.save_config(cfg, path)
            MODULE.set_primary_route("planner", "openrouter", "openrouter/free", path)
            routes = MODULE.load_config(path)["roles"]["planner"]
        self.assertEqual(routes[0], {"provider": "openrouter", "model": "openrouter/free"})
        self.assertEqual(routes[1], {"provider": "gemini", "model": "flash-a"})

    def test_discover_uses_tooken_club_models_endpoint_and_bearer_key(self):
        captured = {}

        def fake_opener(request, timeout=15):
            captured["url"] = request.full_url
            captured["authorization"] = request.get_header("Authorization")
            captured["timeout"] = timeout
            return _Response(json.dumps({"data": [{"id": "example-model"}]}).encode())

        with patch.object(MODULE, "available_keys", return_value={"TOOKENCLUB_API_KEY": "test-secret"}):
            result = MODULE.discover_models(opener=fake_opener)

        self.assertEqual(result, 0)
        self.assertEqual(captured["url"], "https://tooken.club/v1/models")
        self.assertEqual(captured["authorization"], "Bearer test-secret")


if __name__ == "__main__":
    unittest.main()
