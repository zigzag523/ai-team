#!/usr/bin/env python3
"""Безопасное возобновление задачи AI Team после починки конфигурации.

Сценарий (без изменения истории задачи, без платных маршрутов):

1. показать фактическое состояние задачи (статус/этап/причина; секреты
   в выводе не отображаются);
2. проверить конфигурацию бесплатного маршрута роли (preflight:
   policy ∩ router.json ∩ ключ ∩ cooldown — без сетевых запросов);
3. по умолчанию — только отчёт (dry-run); возобновление выполняется
   исключительно с ``--apply`` И только когда конфигурация подтверждена;
4. возобновление идёт штатным механизмом оркестратора (resume_task):
   гейт RouterPolicy/use_router_mode дополнительно гарантирует, что
   платный/неподтверждённый маршрут выбран быть не может.

Использование:
    python scripts/safe_resume.py --root /путь/проекта --id <task-id> [--apply]
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_orchestrator():
    path = REPO_ROOT / ".codex" / "tools" / "ai_team_orchestrator.py"
    spec = importlib.util.spec_from_file_location("_safe_resume_orchestrator", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("Не удалось загрузить оркестратор AI Team.")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _safe_text(value: object, limit: int = 300) -> str:
    """Обрезать текст причины и скрыть всё похожее на секрет."""
    text = str(value or "").replace("\n", " ").strip()
    try:
        from ai_team.secret_scan import contains_secret_like_text
        if contains_secret_like_text(text):
            return "[причина скрыта: похоже на секрет]"
    except Exception:  # noqa: BLE001 — сканер опционален, но текст всё равно режем
        pass
    return text[:limit]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Проверить конфигурацию и безопасно возобновить задачу."
    )
    parser.add_argument("--root", required=True, help="путь к проекту с задачами")
    parser.add_argument("--id", required=True, help="идентификатор задачи")
    parser.add_argument("--apply", action="store_true",
                        help="выполнить возобновление (без флага — только отчёт)")
    parser.add_argument("--codex-bin", default="codex")
    parser.add_argument("--timeout", type=int, default=900)
    args = parser.parse_args(argv)

    root = Path(args.root).expanduser().resolve()
    if not (root / ".git").exists():
        print(f"Отказ: {root} не является git-проектом.")
        return 1

    sys.path.insert(0, str(REPO_ROOT))
    from ai_team.task_store import TaskStore

    try:
        item = TaskStore(root).load(args.id)
    except Exception as exc:  # noqa: BLE001 — задача может отсутствовать
        print(f"Состояние: задача {args.id} не найдена в {root} "
              f"({exc.__class__.__name__}). Возобновление не выполнялось.")
        return 1

    status = str(item.get("status") or "")
    stage = str(item.get("pause_stage") or item.get("interrupted_stage") or "")
    history_len = len(item.get("history") or [])
    print(f"Состояние задачи {args.id}: status={status}, stage={stage or '-'}, "
          f"записей истории={history_len} (история не изменяется).")
    if item.get("error"):
        print(f"Причина: {_safe_text(item.get('error'))}")

    if status != "router_paused":
        print(f"Статус {status!r} не является router_paused — возобновление "
              "по этому сценарию не выполнялось.")
        return 1

    role = "planner" if stage == "plan" else "reviewer" if stage == "review" else None
    if role is None:
        print(f"Этап паузы {stage!r} не распознан — возобновление отклонено.")
        return 1

    from ai_team.config_health import format_preflight, preflight_report
    report = preflight_report()
    health = report.get("roles", {}).get(role, {})
    print(f"Preflight (роль {role}): verdict={report.get('verdict')}, "
          f"ready={health.get('ready')}.")
    for line in format_preflight(report):
        print(f"  {line}")

    if report.get("verdict") == "errors" or not health.get("ready"):
        print("ВОЗОБНОВЛЕНИЕ ОТКЛОНЕНО: конфигурация бесплатного маршрута "
              "не подтверждена. Исправь отчёт выше и повтори; ничего не менялось.")
        return 2

    if not args.apply:
        print("Конфигурация подтверждена. Это dry-run: история и статус не "
              "изменялись. Повтори с --apply для возобновления.")
        return 0

    orchestrator = _load_orchestrator()
    resume_args = SimpleNamespace(root=str(root), id=args.id,
                                  codex_bin=args.codex_bin, timeout=args.timeout)
    try:
        code = orchestrator.resume_task(resume_args)
    except Exception as exc:  # noqa: BLE001 — гейт мог снова отклонить
        print(f"Возобновление не выполнено: {exc.__class__.__name__}: "
              f"{_safe_text(exc)}")
        return 2
    after = TaskStore(root).load(args.id)
    print(f"Итог: status={after.get('status')}, записей истории="
          f"{len(after.get('history') or [])} (дополнено штатной записью "
          f"возобновления).")
    return int(code or 0)


if __name__ == "__main__":
    sys.exit(main())
