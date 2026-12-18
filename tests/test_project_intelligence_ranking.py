from __future__ import annotations

import unittest

from ai_team.project_intelligence import format_profile, relevant_python_symbols


class ProjectIntelligenceRankingTests(unittest.TestCase):
    def setUp(self):
        self.profile = {
            "root": "/tmp/sample",
            "python": {
                "files": 2,
                "functions": 3,
                "classes": 1,
                "local_import_edges": 0,
                "symbols": {
                    "src/orders.py": ["create_order@4", "list_orders@12"],
                    "src/users.py": ["create_user@3"],
                },
            },
            "analysis_cache": {"hits": 2, "misses": 1, "entries": 3},
            "analysis_timing_ms": {"inventory": 1.2, "python_ast": 0.4, "total": 2.1},
        }

    def test_relevance_prefers_matching_path_and_symbols(self):
        ranked = relevant_python_symbols(self.profile, "create order")
        self.assertGreaterEqual(len(ranked), 1)
        self.assertEqual(ranked[0]["path"], "src/orders.py")
        self.assertIn("create", ranked[0]["matched_terms"])
        self.assertIn("order", ranked[0]["matched_terms"])

    def test_profile_renders_relevance_and_timing_as_advisory_data(self):
        rendered = format_profile(self.profile, query="create order")
        self.assertIn("Кандидаты по тексту задачи", rendered)
        self.assertIn("src/orders.py", rendered)
        self.assertIn("inventory=1.2", rendered)

    def test_empty_or_generic_query_has_no_relevance_candidates(self):
        self.assertEqual(relevant_python_symbols(self.profile, ""), [])
        self.assertEqual(relevant_python_symbols(self.profile, "что для это"), [])


if __name__ == "__main__":
    unittest.main()
