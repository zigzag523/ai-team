"""Регрессионные тесты контракта формата плана (первопричина recurring
RuntimeError «В плане нет отдельного раздела с разрешёнными к изменению
файлами»).

Покрыто:
* промпт Router и промпт Codex используют ОДИН канонический заголовок;
* парсер принимает эквивалентные форматы (нумерация, markdown, легаси-заголовок
  Router, нумерованные списки путей) — но не ослабляет проверку путей;
* валидатор по-прежнему отклоняет защищённые/абсолютные/..-пути и каталоги;
* повторная генерация с корректирующей подсказкой при ошибке формата;
* RouterPausedError/лимиты не ретраятся.
"""
from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load_team():
    spec = importlib.util.spec_from_file_location(
        "_t_plan_contract_team", ROOT / ".codex" / "tools" / "ai_team_orchestrator.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class PlanParserFormatTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.team = load_team()

    def test_legacy_router_heading_is_accepted(self):
        # Старые планы, сгенерированные прежним промптом Router, должны
        # оставаться исполняемыми (обратная совместимость).
        plan = (
            "1. Критерии готовности.\n"
            "2. Архитектура.\n"
            "3. Точный список разрешённых относительных файлов\n"
            "- `src/legacy.py`\n"
            "4. Шаги реализации.\n"
        )
        self.assertEqual(self.team.allowed_plan_paths(plan), ["src/legacy.py"])

    def test_markdown_heading_without_number_is_accepted(self):
        plan = (
            "## Архитектура\nтекст\n"
            "### Разрешённые к изменению файлы\n"
            "- `src/new.py`\n"
            "## Этапы реализации\n"
            "- `src/other.py` не должен попасть\n"
        )
        self.assertEqual(self.team.allowed_plan_paths(plan), ["src/new.py"])

    def test_wrong_section_number_and_bold_are_accepted(self):
        plan = (
            "1. Задача\n2. Анализ\n"
            "**4. Разрешённые к изменению файлы**\n"
            "- `a.py`\n"
            "5. Этапы\n"
            "- `b.py` не должен попасть\n"
        )
        self.assertEqual(self.team.allowed_plan_paths(plan), ["a.py"])

    def test_numbered_path_list_is_accepted(self):
        plan = (
            "3. Разрешённые к изменению файлы\n"
            "1. src/one.py\n"
            "2. `src/two.py` — описание\n"
            "4. Этапы реализации\n"
            "- `src/leak.py` не должен попасть\n"
        )
        self.assertEqual(
            self.team.allowed_plan_paths(plan), ["src/one.py", "src/two.py"])

    def test_missing_section_still_fails_with_original_error(self):
        with self.assertRaisesRegex(
                RuntimeError, "нет отдельного раздела"):
            self.team.allowed_plan_paths(
                "1. Задача\n2. Анализ\n3. Шаги\n- `a.py`\n")

    def test_paths_from_later_sections_are_not_collected(self):
        plan = (
            "3. Разрешённые к изменению файлы\n"
            "- `allowed.py`\n"
            "4. Этапы реализации\n"
            "- `src/leak.py`\n"
            "- `other/leak2.py`\n"
        )
        self.assertEqual(self.team.allowed_plan_paths(plan), ["allowed.py"])

    def test_non_path_numbered_heading_terminates_section(self):
        # «4. Тесты.» не должен быть воспринят как путь (иначе секция 4
        # утекла бы в список разрешённых).
        plan = (
            "3. Разрешённые к изменению файлы\n"
            "- `ok.py`\n"
            "4. Тесты.\n"
            "- `tests/leak.py`\n"
        )
        self.assertEqual(self.team.allowed_plan_paths(plan), ["ok.py"])

    def test_read_only_sentinel_still_works(self):
        plan = (
            "3. Разрешённые к изменению файлы\n"
            f"- {self.team.READ_ONLY_FILES_SENTINEL}\n"
            "4. Этапы\n"
        )
        self.assertEqual(self.team.allowed_plan_paths(plan), [])

    def test_missing_section_error_for_router_style_plan_without_heading(self):
        plan = "Планировщик: Router (x)\n\nКритерии...\nШаги...\n- `a.py`"
        with self.assertRaises(RuntimeError):
            self.team.allowed_plan_paths(plan)


class PlanValidatorSecurityTests(unittest.TestCase):
    """Новые форматы НЕ ослабляют безопасность валидатора."""

    @classmethod
    def setUpClass(cls):
        cls.team = load_team()

    def test_protected_path_rejected_in_new_formats(self):
        for heading in (
            "3. Разрешённые к изменению файлы",
            "### Разрешённые к изменению файлы",
            "3. Точный список разрешённых относительных файлов",
            "**4. Разрешённые к изменению файлы**",
        ):
            with self.subTest(heading=heading):
                plan = f"{heading}\n- `secret_store/a.secret`\n4. Этапы"
                with self.assertRaisesRegex(RuntimeError, "защищённый"):
                    self.team.validate_execution_scope(
                        {"plan": plan, "baseline_paths": []}, Path("/repo"))

    def test_absolute_traversal_and_directory_rejected(self):
        base = "3. Разрешённые к изменению файлы\n{}\n4. Этапы"
        with self.assertRaisesRegex(RuntimeError, "недопустимый путь"):
            self.team.validate_execution_scope(
                {"plan": base.format("- `/etc/passwd`"), "baseline_paths": []},
                Path("/repo"))
        with self.assertRaisesRegex(RuntimeError, "недопустимый путь"):
            self.team.validate_execution_scope(
                {"plan": base.format("- `../outside.py`"), "baseline_paths": []},
                Path("/repo"))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "src").mkdir()
            with self.assertRaisesRegex(RuntimeError, "каталог"):
                self.team.validate_execution_scope(
                    {"plan": base.format("- `src/`"), "baseline_paths": []},
                    root)

    def test_baseline_dirty_file_rejected_via_numbered_list(self):
        plan = (
            "3. Разрешённые к изменению файлы\n"
            "1. bot/service.py\n"
            "4. Этапы\n"
        )
        with self.assertRaisesRegex(RuntimeError, "уже изменённый"):
            self.team.validate_execution_scope(
                {"plan": plan, "baseline_paths": ["bot/service.py"]},
                Path("/repo"))


class PlanPromptContractTests(unittest.TestCase):
    """Оба промпта (Router и Codex) требуют канонический заголовок."""

    @classmethod
    def setUpClass(cls):
        cls.team = load_team()

    def test_router_prompt_contains_canonical_section_and_sentinel(self):
        captured = {}

        def fake_generate(root, role, prompt, system, max_tokens, **kwargs):
            captured["prompt"] = prompt
            return "текст", "model-x"

        item = {"request": "Тест", "baseline_paths": [], "id": "t1"}
        with patch.object(self.team, "use_router_mode", return_value=True), \
                patch.object(self.team, "_router_generate", fake_generate), \
                patch.object(self.team, "run_stage_tool_loop") as loop:
            loop.side_effect = RuntimeError("no tools")
            # research="off" идёт через _router_generate
            self.team.router_plan(Path("/repo"), item, research="off")
        prompt = captured["prompt"]
        self.assertIn("3. Разрешённые к изменению файлы", prompt)
        self.assertIn("Нет файлов для изменения (read-only исследование)", prompt)

    def test_codex_prompt_contains_canonical_section(self):
        item = {"request": "Тест", "baseline_paths": []}
        prompt = self.team.build_plan_prompt(item)
        self.assertIn("3. Разрешённые к изменению файлы", prompt)
        self.assertIn("заголовки разделов сохраняй дословно", prompt.lower())


class PlanRegenerationTests(unittest.TestCase):
    """Один повтор с корректирующей подсказкой при ошибке формата."""

    @classmethod
    def setUpClass(cls):
        cls.team = load_team()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_codex_regenerates_after_missing_section(self):
        invalid = "1. Задача\n2. Анализ\n3. Шаги\n- `a.py`\n"
        valid = (
            "1. Задача\n2. Анализ\n"
            "3. Разрешённые к изменению файлы\n- `src/x.py`\n"
            "4. Этапы\n"
        )
        calls = []

        def fake_run_codex(prompt, *args, **kwargs):
            calls.append(prompt)
            return invalid if len(calls) == 1 else valid

        item = {"request": "Тест", "baseline_paths": []}
        with patch.object(self.team, "use_router_mode", return_value=False), \
                patch.object(self.team, "run_codex", fake_run_codex), \
                patch.object(self.team, "analyze_project",
                             return_value={"generated_at": "", "schema_version": 1}), \
                patch.object(self.team, "save_profile", return_value=None):
            plan, source = self.team.generate_plan_for_item(
                self.root, item, "codex", "codex", 10)
        self.assertEqual(plan, valid)
        self.assertEqual(source, "codex-explicit")
        self.assertEqual(len(calls), 2, "должна быть ровно одна повторная генерация")
        self.assertNotIn("ПОВТОРНАЯ ПОПЫТКА", calls[0])
        self.assertIn("ПОВТОРНАЯ ПОПЫТКА", calls[1])
        self.assertIn("нет отдельного раздела", calls[1])

    def test_regeneration_exhausted_raises_original_error(self):
        invalid = "1. Задача\n2. Анализ\n3. Шаги\n- `a.py`\n"
        calls = []

        def fake_run_codex(prompt, *args, **kwargs):
            calls.append(prompt)
            return invalid

        item = {"request": "Тест", "baseline_paths": []}
        with patch.object(self.team, "use_router_mode", return_value=False), \
                patch.object(self.team, "run_codex", fake_run_codex), \
                patch.object(self.team, "analyze_project",
                             return_value={"generated_at": "", "schema_version": 1}), \
                patch.object(self.team, "save_profile", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "нет отдельного раздела"):
                self.team.generate_plan_for_item(
                    self.root, item, "codex", "codex", 10)
        self.assertEqual(len(calls), 2, "ретрай ограничен одной повторной попыткой")

    def test_router_mode_regenerates_with_correction(self):
        invalid = "1. Критерии\n2. Архитектура\n3. Шаги\n- `a.py`\n"
        valid = (
            "1. Критерии\n2. Архитектура\n"
            "3. Разрешённые к изменению файлы\n- `src/y.py`\n"
            "4. Шаги\n"
        )
        calls = []

        def fake_router_plan(root, item, **kwargs):
            calls.append(kwargs.get("correction", ""))
            return (invalid if len(calls) == 1 else valid), {"status": "off"}

        item = {"request": "Тест", "baseline_paths": [], "id": "t1"}
        with patch.object(self.team, "use_router_mode", return_value=True), \
                patch.object(self.team, "router_plan", fake_router_plan), \
                patch.object(self.team, "analyze_project",
                             return_value={"generated_at": "", "schema_version": 1}), \
                patch.object(self.team, "save_profile", return_value=None):
            plan, source = self.team.generate_plan_for_item(
                self.root, item, "router", "codex", 10)
        self.assertEqual(plan, valid)
        self.assertEqual(source, "router")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], "")
        self.assertIn("ПОВТОРНАЯ ПОПЫТКА", calls[1])

    def test_router_paused_is_not_retried(self):
        calls = {"n": 0}

        def fake_use_router_mode(*args, **kwargs):
            calls["n"] += 1
            raise self.team.RouterPausedError("ROUTER_STOP:no_free_routes:x")

        item = {"request": "Тест", "baseline_paths": []}
        with patch.object(self.team, "use_router_mode", fake_use_router_mode), \
                patch.object(self.team, "run_codex") as codex, \
                patch.object(self.team, "analyze_project",
                             return_value={"generated_at": "", "schema_version": 1}), \
                patch.object(self.team, "save_profile", return_value=None):
            with self.assertRaises(self.team.RouterPausedError):
                self.team.generate_plan_for_item(
                    self.root, item, "auto", "codex", 10)
        self.assertEqual(calls["n"], 1, "пауза Router не должна ретраиться")
        codex.assert_not_called()

    def test_secret_like_plan_is_retried_then_rejected(self):
        secret_plan = "3. Разрешённые к изменению файлы\n- `sk-live-abcdef123456.py`\n4. Этапы\n"
        calls = []

        def fake_run_codex(prompt, *args, **kwargs):
            calls.append(prompt)
            return secret_plan

        item = {"request": "Тест", "baseline_paths": []}
        with patch.object(self.team, "use_router_mode", return_value=False), \
                patch.object(self.team, "run_codex", fake_run_codex), \
                patch.object(self.team, "analyze_project",
                             return_value={"generated_at": "", "schema_version": 1}), \
                patch.object(self.team, "save_profile", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "секрет"):
                self.team.generate_plan_for_item(
                    self.root, item, "codex", "codex", 10)
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
