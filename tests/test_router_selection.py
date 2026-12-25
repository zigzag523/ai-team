from __future__ import annotations

import unittest

from ai_team.router_selection import classify_task_complexity, rank_free_routes


class RouterSelectionTests(unittest.TestCase):
    def test_short_general_task_is_simple_without_model_call(self):
        self.assertEqual(classify_task_complexity("general", "Translate hello"), "simple")

    def test_architecture_and_security_tasks_are_complex(self):
        self.assertEqual(
            classify_task_complexity("planner", "Perform a security audit of the architecture"),
            "complex",
        )

    def test_simple_tasks_prefer_lightweight_free_model_ids(self):
        routes = [
            {"provider": "openrouter", "model": "provider/pro-model"},
            {"provider": "gemini", "model": "gemini-flash-lite"},
        ]
        ranked = rank_free_routes("general", "simple", routes)
        self.assertEqual(ranked[0]["model"], "gemini-flash-lite")

    def test_complex_planning_prefers_reasoning_model_ids(self):
        routes = [
            {"provider": "gemini", "model": "gemini-flash"},
            {"provider": "openrouter", "model": "provider/reasoning-pro"},
        ]
        ranked = rank_free_routes("planner", "complex", routes)
        self.assertEqual(ranked[0]["model"], "provider/reasoning-pro")

    def test_non_gemini_and_openrouter_routes_are_never_selected(self):
        routes = [
            {"provider": "groq", "model": "fast-model"},
            {"provider": "cerebras", "model": "reasoning-model"},
        ]
        self.assertEqual(rank_free_routes("planner", "complex", routes), [])

    def test_unknown_model_names_keep_configured_order(self):
        routes = [
            {"provider": "gemini", "model": "custom-a"},
            {"provider": "openrouter", "model": "custom-b"},
        ]
        self.assertEqual(rank_free_routes("coder", "normal", routes), routes)


if __name__ == "__main__":
    unittest.main()
