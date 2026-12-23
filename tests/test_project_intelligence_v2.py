from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_team.project_intelligence import (
    analyze_project,
    format_profile,
    load_profile,
    rank_critical_warnings,
    rank_project_files,
    rank_warnings,
    relevant_python_symbols,
    save_profile,
)


def _file(
    path: str,
    symbols: tuple[str, ...] = (),
    *,
    test: bool = False,
    entrypoint: bool = False,
    manifest: bool = False,
    large: bool = False,
    mtime: int = 0,
) -> dict:
    package = path.split("/", 1)[0] if "/" in path else ""
    return {
        "path": path,
        "size": 128,
        "suffix": Path(path).suffix,
        "language": "Python" if path.endswith(".py") else "",
        "is_test": test,
        "is_entrypoint": entrypoint,
        "is_manifest": manifest,
        "is_large": large,
        "package": package,
        "mtime": mtime,
        "symbols": list(symbols),
    }


def _profile(
    files: list[dict],
    *,
    edges: tuple[tuple[str, str], ...] = (),
    warnings: list[dict] | None = None,
    generated_at: str = "2026-06-01T00:00:00+00:00",
    recommendations: list[str] | None = None,
    root: str = "/tmp/project-intelligence-v2-fixture",
) -> dict:
    return {
        "schema_version": 1,
        "context_version": 2,
        "generated_at": generated_at,
        "root": root,
        "inventory": {
            "files": len(files),
            "directories": 1,
            "total_bytes": sum(item.get("size", 0) for item in files),
            "truncated": False,
        },
        "files": files,
        "python": {
            "edges": [{"from": source, "to": target} for source, target in edges],
            "symbols": {
                item["path"]: item.get("symbols", [])
                for item in files
                if item.get("symbols")
            },
        },
        "warnings": list(warnings or []),
        "recommendations": list(recommendations or []),
    }


def _warning(
    title: str,
    detail: str,
    *,
    path: str | None = None,
    critical: bool = True,
    severity: str = "critical",
    updated_at: str = "2026-06-01T00:00:00+00:00",
    kind: str = "security_constraint",
) -> dict:
    return {
        "id": "w_" + title.lower()[:24],
        "kind": kind,
        "severity": severity,
        "priority": 0,
        "critical": critical,
        "title": title,
        "detail": detail,
        "path": path,
        "paths": [path] if path else [],
        "line": 1,
        "source": "test",
        "status": "approved",
        "confidence": 0.95,
        "updated_at": updated_at,
        "reliability": "high",
        "reasons": ["test"],
        "stale": False,
    }


def _reorder_keys(value):
    if isinstance(value, dict):
        return {
            key: _reorder_keys(value[key])
            for key in reversed(list(value))
        }
    if isinstance(value, list):
        return [_reorder_keys(item) for item in value]
    return value


class ProjectIntelligenceV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.base = Path(self._temp.name)
        self.state = self.base / "state"
        self._env = patch.dict(
            os.environ, {"XDG_STATE_HOME": str(self.state)}
        )
        self._env.start()
        self.addCleanup(self._env.stop)

    def _analyze(self, root: Path) -> dict:
        return analyze_project(root, include_memory=False)

    def test_relevant_files_rank_above_alphabetical_noise(self):
        root = self.base / "relevant"
        root.mkdir()
        for index in range(80):
            (root / f"module_{index:02d}.py").write_text(
                f"class Module{index}:\n    pass\n\n"
                f"def run_{index}():\n    return None\n",
                encoding="utf-8",
            )
        (root / "router_service.py").write_text(
            "class RouterService:\n    pass\n\n"
            "def cooldown_route():\n    return None\n",
            encoding="utf-8",
        )
        profile = self._analyze(root)

        ranked = rank_project_files(profile, "router cooldown", limit=20)
        self.assertTrue(ranked)
        self.assertEqual(ranked[0]["path"], "router_service.py")
        self.assertGreater(ranked[0]["score"], 0)
        self.assertNotIn("module_00.py", [item["path"] for item in ranked[:5]])

        rendered = format_profile(profile, 8_000, "router cooldown")
        self.assertLessEqual(len(rendered), 8_000)
        self.assertLess(
            rendered.index("router_service.py"),
            rendered.find("module_00.py")
            if "module_00.py" in rendered
            else len(rendered),
        )

    def test_dependency_edges_boost_related_files(self):
        profile = _profile(
            [
                _file("core/api.py", ("handler@1",)),
                _file("core/db.py"),
                _file("core/router.py"),
                _file("misc/legacy.py"),
            ],
            edges=(
                ("core/api.py", "core/db.py"),
                ("core/router.py", "core/api.py"),
            ),
        )

        ranked = rank_project_files(profile, "api handler", limit=10)
        paths = [item["path"] for item in ranked]
        self.assertIn("core/db.py", paths[:3])
        self.assertIn("core/router.py", paths[:3])
        self.assertNotIn("misc/legacy.py", paths[:3])
        self.assertIn(
            "dependency:import",
            ranked[[item["path"] for item in ranked].index("core/db.py")]["reasons"],
        )

        rendered = format_profile(profile, 4_000, "api handler")
        self.assertIn("core/api.py -> core/db.py", rendered)
        self.assertLessEqual(len(rendered), 4_000)

    def test_critical_warnings_survive_small_context_limit(self):
        warnings = [
            _warning(
                "SECURITY: never log tokens",
                "Never log access tokens in production.",
                path="auth/session.py",
            ),
            _warning(
                "CRITICAL defect: parser loses payments",
                "Critical defect: malformed invoices can drop payments.",
                path="billing/parser.py",
                kind="critical_defect",
            ),
            _warning(
                "MIGRATION pending: tenant_id",
                "Pending migration: add tenant_id; do not apply without backup.",
                path="db/migrations.py",
                kind="migration",
            ),
        ]
        files = [
            _file(f"bulk/module_{index:03d}.py")
            for index in range(80)
        ]
        profile = _profile(files, warnings=warnings)

        for limit in (2_500, 1_200, 900):
            rendered = format_profile(profile, limit, "billing parser")
            self.assertLessEqual(len(rendered), limit)
            for warning in warnings:
                self.assertIn(warning["title"], rendered)
                self.assertIn(warning["path"], rendered)
            self.assertLess(
                rendered.index("КРИТИЧНЫЕ ПРЕДУПРЕЖДЕНИЯ"),
                rendered.find("РАНЖИРОВАННЫЕ ФАЙЛЫ")
                if "РАНЖИРОВАННЫЕ ФАЙЛЫ" in rendered
                else len(rendered),
            )

    def test_stale_warning_does_not_outrank_fresh_warning(self):
        warnings = [
            _warning(
                "OLD_STALE_TOKEN",
                "Old token rule.",
                path="core/db.py",
                updated_at="2020-01-01T00:00:00+00:00",
            ),
            _warning(
                "NEW_FRESH_TOKEN",
                "New token rule.",
                path="core/api.py",
                updated_at="2026-05-01T00:00:00+00:00",
            ),
        ]
        profile = _profile(
            [_file("core/api.py"), _file("core/db.py")],
            warnings=warnings,
        )

        critical = rank_critical_warnings(profile, "token")
        self.assertEqual(critical[0]["title"], "NEW_FRESH_TOKEN")
        self.assertTrue(critical[1]["stale"])

        rendered = format_profile(profile, 3_000, "token")
        self.assertLess(
            rendered.index("NEW_FRESH_TOKEN"),
            rendered.index("OLD_STALE_TOKEN"),
        )
        self.assertIn("[УСТАРЕЛО]", rendered)

    def test_duplicates_do_not_inflate_context(self):
        warning = _warning(
            "Duplicate warning",
            "UNIQUE_DUPLICATE_WARNING_TOKEN",
            path="notes/constraints.py",
        )
        profile = _profile(
            [
                _file("dup.py", ("target_function@",)),
                _file("a.py"),
                _file("b.py"),
                _file("notes/constraints.py"),
            ],
            edges=(
                ("a.py", "b.py"),
                ("a.py", "b.py"),
                ("dup.py", "a.py"),
            ),
            warnings=[warning, dict(warning), dict(warning)],
        )

        self.assertEqual(len(rank_warnings(profile, "duplicate target")), 1)
        ranked = rank_project_files(profile, "duplicate target", limit=20)
        paths = [item["path"] for item in ranked]
        self.assertEqual(len(paths), len(set(paths)))
        self.assertIn("dup.py", paths[:5])

        rendered = format_profile(profile, 4_000, "duplicate target")
        self.assertLessEqual(len(rendered), 4_000)
        self.assertEqual(
            rendered.count("UNIQUE_DUPLICATE_WARNING_TOKEN"), 1
        )
        self.assertEqual(rendered.count("a.py -> b.py"), 1)

    def test_rendering_is_deterministic_and_order_independent(self):
        profile = _profile(
            [
                _file("billing/api.py", ("invoice@1",)),
                _file("billing/db.py"),
                _file("misc/legacy.py"),
            ],
            edges=(("billing/api.py", "billing/db.py"),),
            warnings=[
                _warning(
                    "Billing invariant",
                    "Billing totals must be recomputed from ledger entries.",
                    path="billing/api.py",
                )
            ],
        )
        first = format_profile(profile, 5_000, "invoice ledger")
        second = format_profile(profile, 5_000, "invoice ledger")
        self.assertEqual(first, second)

        reordered = _reorder_keys(profile)
        self.assertEqual(format_profile(reordered, 5_000, "invoice ledger"), first)

        round_triple = json.loads(json.dumps(profile))
        self.assertEqual(
            format_profile(round_triple, 5_000, "invoice ledger"),
            first,
        )

        again = rank_project_files(profile, "invoice ledger", limit=20)
        self.assertEqual(
            [(item["path"], item["score"]) for item in again],
            [(item["path"], item["score"]) for item in rank_project_files(profile, "invoice ledger", limit=20)],
        )

    def test_legacy_interfaces_and_profile_roundtrip(self):
        root = self.base / "legacy"
        (root / "pkg").mkdir(parents=True)
        (root / "tests").mkdir()
        (root / "README.md").write_text("# Demo\n", encoding="utf-8")
        (root / "pyproject.toml").write_text(
            '[project]\nname = "demo"\ndependencies = ["pytest"]\n',
            encoding="utf-8",
        )
        (root / "main.py").write_text(
            "from pkg.service import run\n\ndef main():\n    return run()\n",
            encoding="utf-8",
        )
        (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
        (root / "pkg" / "service.py").write_text(
            "class Service:\n    pass\n\ndef run():\n    return Service()\n",
            encoding="utf-8",
        )
        (root / "tests" / "test_main.py").write_text(
            "def test_smoke():\n    assert True\n",
            encoding="utf-8",
        )

        profile = analyze_project(root, include_memory=False)
        self.assertEqual(profile["schema_version"], 1)
        self.assertIn("main.py", profile["file_paths"])
        self.assertIn(
            {"from": "main", "to": "pkg.service"},
            profile["python"]["edges"],
        )
        self.assertEqual(profile["context_version"], 2)

        symbols = relevant_python_symbols(profile, "service run", limit=10)
        self.assertTrue(symbols)
        self.assertIn("path", symbols[0])
        self.assertIn("score", symbols[0])
        self.assertIn("matched_terms", symbols[0])
        self.assertIn("symbols", symbols[0])

        positional = format_profile(profile, 2_000, "main")
        keyword = format_profile(profile, max_chars=2_000, query="main")
        self.assertEqual(positional, keyword)
        self.assertLessEqual(len(positional), 2_000)

        target = save_profile(root, profile)
        self.assertEqual(load_profile(target), profile)

    def test_legacy_profile_without_files_records_still_ranks(self):
        legacy = {
            "schema_version": 1,
            "generated_at": "2026-06-01T00:00:00+00:00",
            "root": "/tmp/legacy-profile",
            "inventory": {"files": 3, "directories": 1, "total_bytes": 300, "truncated": False},
            "file_paths": ["main.py", "pkg/service.py", "tests/test_service.py"],
            "python": {
                "edges": [{"from": "main", "to": "pkg.service"}],
                "symbols": {
                    "main": ["main@1"],
                    "pkg/service.py": ["Service@1", "run@4"],
                    "tests/test_service.py": ["test_smoke@1"],
                },
            },
            "entrypoints": [{"path": "main.py", "reason": "entry"}],
            "tests": {"files": 1, "paths": ["tests/test_service.py"], "frameworks": ["pytest"]},
            "manifests": ["pyproject.toml"],
            "warnings": [
                _warning(
                    "Legacy critical warning",
                    "Keep the service boundary intact.",
                    path="pkg/service.py",
                )
            ],
            "recommendations": [],
        }

        ranked = rank_project_files(legacy, "service run", limit=10)
        self.assertEqual(ranked[0]["path"], "pkg/service.py")
        rendered = format_profile(legacy, 3_000, "service run")
        self.assertLessEqual(len(rendered), 3_000)
        self.assertIn("main.py -> pkg/service.py", rendered)
        self.assertIn("Legacy critical warning", rendered)

    def test_corrupt_memory_does_not_break_analysis(self):
        from ai_team.project_memory import project_id_for

        root = self.base / "corrupt-memory"
        root.mkdir()
        (root / "app.py").write_text("def main():\n    pass\n", encoding="utf-8")
        memory_dir = (
            self.state / "ai-team" / "project-memory" / project_id_for(root)
        )
        memory_dir.mkdir(parents=True)
        (memory_dir / "memory.json").write_text("{broken", encoding="utf-8")

        profile = analyze_project(root)
        self.assertEqual(profile["data_quality"]["memory_status"], "unavailable")
        rendered = format_profile(profile, 3_000, "main")
        self.assertLessEqual(len(rendered), 3_000)
        self.assertIn("Project Memory недоступна", rendered)

    def test_many_critical_warnings_survive_context_limit(self):
        profile = {
            "generated_at": "2026-06-01T00:00:00+00:00",
            "root": str(self.base / "many-critical"),
            "files": [
                {
                    "path": f"file{index}.py",
                    "symbols": [f"func_{index}@1"],
                    "is_test": False,
                    "is_entrypoint": False,
                    "is_manifest": False,
                    "package": "",
                }
                for index in range(100)
            ],
            "python": {"edges": [], "symbols": {}},
            "warnings": [
                _warning(
                    f"Critical {index}",
                    f"Do not break architecture invariant number {index}.",
                    path=f"file{index}.py",
                )
                for index in range(20)
            ],
        }
        for limit in (2_000, 4_000, 8_000):
            rendered = format_profile(profile, limit, "invariant")
            self.assertLessEqual(len(rendered), limit)
            for index in range(20):
                self.assertIn(f"Critical {index}", rendered)

    def test_tiny_budget_never_exceeds_limit(self):
        profile = {
            "generated_at": "2026-06-01T00:00:00+00:00",
            "root": str(self.base / "tiny"),
            "files": [],
            "python": {"edges": [], "symbols": {}},
            "warnings": [
                _warning("Critical one", "Do not break the first invariant.", path="a.py"),
                _warning("Critical two", "Do not break the second invariant.", path="b.py"),
                _warning("Critical three", "Do not break the third invariant.", path="c.py"),
            ],
        }
        for limit in (1, 5, 20, 50, 200, 900):
            rendered = format_profile(profile, limit, "invariant")
            self.assertLessEqual(len(rendered), limit)

    def test_legacy_files_without_symbols_are_enriched(self):
        profile = {
            "generated_at": "2026-06-01T00:00:00+00:00",
            "root": str(self.base / "legacy-enrich"),
            "file_paths": ["pkg/service.py"],
            "files": [
                {
                    "path": "pkg/service.py",
                    "suffix": ".py",
                    "size": 10,
                    "is_test": False,
                    "is_entrypoint": False,
                    "is_manifest": False,
                }
            ],
            "python": {"edges": [], "symbols": {"pkg/service.py": ["run@1"]}},
            "warnings": [],
        }
        ranked = rank_project_files(profile, "run", limit=5)
        self.assertEqual(ranked[0]["path"], "pkg/service.py")
        self.assertIn("run@1", ranked[0]["symbols"])

    def test_empty_corrupt_and_malformed_profiles_do_not_raise(self):
        corrupt = self.base / "corrupt.json"
        corrupt.write_text("{not-json", encoding="utf-8")
        self.assertEqual(load_profile(corrupt), {})
        self.assertIn("PROJECT PROFILE", format_profile(load_profile(corrupt)))

        self.assertIn("PROJECT PROFILE", format_profile({}))
        self.assertIn("PROJECT PROFILE", format_profile(None))  # type: ignore[arg-type]

        malformed = {
            "files": "not-a-list",
            "python": [],
            "warnings": {},
            "inventory": None,
            "dependency_names": object(),
            "entrypoints": {},
            "tests": [],
        }
        rendered = format_profile(malformed, 1_000)
        self.assertLessEqual(len(rendered), 1_000)
        self.assertIn("PROJECT PROFILE", rendered)

        empty_root = self.base / "empty"
        empty_root.mkdir()
        empty_profile = analyze_project(empty_root, include_memory=False)
        self.assertEqual(empty_profile["inventory"]["files"], 0)
        empty_rendered = format_profile(empty_profile, 1_000)
        self.assertLessEqual(len(empty_rendered), 1_000)
        self.assertIn("PROJECT PROFILE", empty_rendered)

    def test_static_warnings_are_extracted_from_docs(self):
        root = self.base / "docs"
        root.mkdir()
        (root / "README.md").write_text(
            "# Demo\n\nDo not modify generated files.\n",
            encoding="utf-8",
        )
        (root / "SECURITY.md").write_text(
            "Never commit access tokens.\n",
            encoding="utf-8",
        )
        (root / "app.py").write_text("def main():\n    pass\n", encoding="utf-8")

        profile = self._analyze(root)
        details = " ".join(warning.get("detail", "") for warning in profile["warnings"])
        self.assertIn("Do not modify generated files.", details)
        self.assertIn("Never commit access tokens.", details)
        self.assertTrue(
            any(
                warning.get("critical")
                and warning.get("kind") == "security_constraint"
                for warning in profile["warnings"]
            )
        )
        rendered = format_profile(profile, 4_000, "tokens")
        self.assertIn("Never commit access tokens.", rendered)

    def test_approved_memory_constraints_are_included(self):
        from ai_team.project_memory import ProjectMemoryStore

        root = self.base / "memory"
        root.mkdir()
        (root / "app.py").write_text("def main():\n    pass\n", encoding="utf-8")
        store = ProjectMemoryStore(root)
        entry, _ = store.add(
            "constraints",
            "Payments must stay isolated behind app/payments/gateway.py.",
            source="test",
            confidence=1.0,
        )
        store.approve(entry["id"])

        profile = analyze_project(root, include_memory=True)
        self.assertTrue(
            any(
                warning.get("source", "").startswith("memory:")
                and "isolated behind" in warning.get("detail", "")
                for warning in profile["warnings"]
            )
        )
        rendered = format_profile(profile, 4_000, "payments")
        self.assertIn("isolated behind app/payments/gateway.py", rendered)


if __name__ == "__main__":
    unittest.main()