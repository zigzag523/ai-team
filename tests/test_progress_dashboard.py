"""Тесты Telegram Progress Dashboard (v2).

Все тесты используют временные каталоги и фейковый Telegram API: ни одно
сообщение не отправляется в реальный чат.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ai_team.progress_dashboard import (
    ProgressBoard,
    ProgressStateStore,
    collect_task_progress,
    render_task_card,
    render_task_list,
    render_overview,
)
from ai_team.runtime_monitor import EventStore
from ai_team.task_store import TaskStore


def iso(delta_seconds: float = 0, *, base: datetime | None = None) -> str:
    moment = (base or datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)) + timedelta(seconds=delta_seconds)
    return moment.isoformat()


def task_by_id(root: Path, task_id: str) -> dict:
    for item in TaskStore(root).list():
        if item.get("id") == task_id:
            return item
    raise KeyError(task_id)


def make_task(root: Path, title: str = "Тестовая задача", *, status: str = "executing",
              **fields) -> str:
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    store = TaskStore(root)
    task = store.create(title, "Выполнить тестовую задачу", baseline_paths=["."])
    task["status"] = status
    task.update(fields)
    store.save(task)
    return task["id"]


class FakeAPI:
    def __init__(self, *, fail_edit: bool = False, retry_after: float = 30.0):
        self.sends: list[str] = []
        self.edits: list[tuple[int, str]] = []
        self.messages = 100
        self.fail_edit = fail_edit
        self.retry_after = retry_after

    def send(self, chat_id: int, text: str, keyboard=None) -> dict:
        self.messages += 1
        self.sends.append(text)
        return {"message_id": self.messages}

    def edit(self, chat_id: int, message_id: int, text: str, keyboard=None) -> None:
        if self.fail_edit:
            error = RuntimeError("telegram retry after")
            error.retry_after = self.retry_after  # type: ignore[attr-defined]
            raise error
        self.edits.append((message_id, text))

    def answer_callback(self, callback_id: str) -> None:
        return None


def make_env(root: Path, api: FakeAPI, *, state_home: Path | None = None,
             usage=(), tools=(), clock=None, min_task_interval: float = 0,
             min_chat_interval: float = 0, timer_interval: float = 10_000,
             events: EventStore | None = None):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    if events is None:
        events = EventStore(TaskStore(root).directory)
    state = ProgressStateStore(root, state_home=state_home or (Path(state_home or root) / "state"))
    board = ProgressBoard(
        root, api, 123, events=events, state_store=state,
        clock=clock or (lambda: time.time()),
        min_task_interval=min_task_interval,
        min_chat_interval=min_chat_interval,
        timer_interval=timer_interval,
        usage_loader=lambda: list(usage),
        tool_loader=lambda: list(tools),
    )
    return board, events, state


def emit_sequence(events: EventStore, task_id: str, specs, *, start: datetime | None = None):
    """Emit events with explicit, monotonic journal timestamps."""
    base = start or datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
    emitted: list[int] = []
    for event_type, stage, offset in specs:
        payload = {"stage": stage} if stage else {}
        events.emit(
            event_type,
            task_id=task_id,
            payload=payload or None,
        )
        emitted.append(offset)
    lines = [json.loads(line) for line in events.path.read_text(encoding="utf-8").splitlines()]
    for line, offset in zip(lines, emitted):
        line["at"] = (base + timedelta(seconds=offset)).isoformat()
    events.path.write_text(
        "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines),
        encoding="utf-8",
    )
    return events


def stages_progress(task: dict, events, *, usage=(), tools=(), now: float,
                    previous_high_water: int | None = None):
    return collect_task_progress(
        task, events, usage_events=list(usage), tool_events=list(tools), now=now,
        previous_high_water=previous_high_water,
    )


# ---------------------------------------------------------------------------
# 1. Создание карточки и базовый рендеринг
# ---------------------------------------------------------------------------

def test_task_card_created_shows_real_state_and_no_invented_metrics(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Улучшение Project Intelligence", status="created")
    board, events, state = make_env(root, FakeAPI(), usage=(), tools=())
    board.show_task(123, None, task_id)
    text = board.api.sends[-1]
    assert "ВЫПОЛНЕНИЕ ЗАДАЧИ" in text
    assert "Создана" in text
    assert "Нет данных" in text
    # Не навязываем 100% и не придумываем модель/токены.
    assert "100%" not in text


def test_progress_does_not_use_elapsed_time(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Долгая задача", status="executing", active_stage="executing")
    task = task_by_id(root, task_id)
    now = time.time()
    old = now - 7200
    task["created_at"] = datetime.fromtimestamp(old, tz=timezone.utc).isoformat()
    task["updated_at"] = datetime.fromtimestamp(now - 60, tz=timezone.utc).isoformat()
    events = EventStore(TaskStore(root).directory)
    emit_sequence(events, task_id, [
        ("task.created", None, 0),
        ("task.started", None, 1),
        ("task.stage_started", "planning", 2),
        ("task.stage_completed", "planning", 3),
        ("task.stage_started", "executing", 4),
    ])
    progress = stages_progress(task, events.tail(100), now=now + 1000)
    assert progress.percent is not None
    # Три завершённых этапа из четырёх видимых; старая дата не добавляет процентов.
    assert progress.percent == round(3 / 4 * 100, 1)
    assert progress.percent < 90


# ---------------------------------------------------------------------------
# 2-3. Обновление сообщения и этапы
# ---------------------------------------------------------------------------

def test_new_event_edits_existing_message_instead_of_sending(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Обновление карточки", status="executing", active_stage="executing")
    api = FakeAPI()
    board, events, state = make_env(root, api, usage=(), tools=())
    board.show_task(123, None, task_id)
    message_id = state.task_message(123, task_id)
    assert message_id is not None and len(api.sends) == 1

    event = events.emit("task.stage_completed", task_id=task_id, payload={"stage": "executing"})
    board.observe([event])
    assert board.tick(time.time()) == 1
    assert len(api.sends) == 1
    assert len(api.edits) == 1
    assert api.edits[0][0] == message_id


def test_stages_section_lists_lifecycle_with_statuses_and_times(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Жизненный цикл", status="reviewed", active_stage="executing")
    events = EventStore(TaskStore(root).directory)
    base = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
    specs = [
        ("task.created", None, 0), ("task.started", None, 1),
        ("task.stage_started", "planning", 2), ("task.stage_completed", "planning", 3),
        ("task.stage_started", "executing", 4), ("task.stage_completed", "executing", 5),
        ("task.stage_started", "verification", 6), ("task.stage_completed", "verification", 7),
        ("task.stage_started", "testing", 8), ("task.stage_completed", "testing", 9),
        ("task.stage_started", "result", 10), ("task.stage_completed", "result", 11),
        ("task.stage_started", "done", 12), ("task.stage_completed", "done", 13),
        ("task.completed", None, 14),
    ]
    emit_sequence(events, task_id, specs)
    task = task_by_id(root, task_id)
    progress = stages_progress(task, events.tail(100), now=base.timestamp() + 100)
    text = render_task_card(progress, section="stages", now=base.timestamp() + 100)
    for title in ("Планирование", "Выполнение изменений", "Проверка изменений",
                  "Тестирование", "Подготовка результата", "Завершение"):
        assert title in text
    assert "100%" in text or "Все этапы завершены" in text


def test_stage_duration_is_measured(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Длительность", status="executing", active_stage="executing")
    events = EventStore(TaskStore(root).directory)
    base = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
    specs = [
        ("task.created", None, 0), ("task.started", None, 1),
        ("task.stage_started", "planning", 2), ("task.stage_completed", "planning", 602),
        ("task.stage_started", "executing", 603),
    ]
    emit_sequence(events, task_id, specs)
    task = task_by_id(root, task_id)
    progress = stages_progress(task, events.tail(100), now=base.timestamp() + 1000)
    planning = next(stage for stage in progress.stages if stage.key == "planning")
    assert planning.duration_seconds == pytest.approx(600)
    assert "10:00" in render_task_card(progress, section="stages", now=base.timestamp() + 1000)


# ---------------------------------------------------------------------------
# 4-6. Модели, смена маршрута, инструменты, неизвестные данные
# ---------------------------------------------------------------------------

def test_model_change_is_reported_for_agent(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Смена модели", status="executing", active_stage="executing")
    events = EventStore(TaskStore(root).directory)
    emit_sequence(events, task_id, [("task.created", None, 0), ("task.started", None, 1)])
    usage = [
        {"id": "1", "status": "success", "at": "2026-12-23T12:00:00+00:00",
         "task_id": task_id, "role": "coder", "provider": "openrouter",
         "model": "openai/gpt-5-mini", "tokens": 1000},
        {"id": "2", "status": "success", "at": "2026-12-23T12:05:00+00:00",
         "task_id": task_id, "role": "coder", "provider": "google",
         "model": "gemini-3-pro", "tokens": 2000},
    ]
    task = task_by_id(root, task_id)
    progress = stages_progress(task, events.tail(100), usage=usage, now=1766501000)
    coder = next(agent for agent in progress.agents if agent.role == "coder")
    assert coder.change_note
    assert "Смена маршрута" in coder.change_note
    assert "Смена маршрута" in render_task_card(progress, section="agents", now=1766501000)


def test_tool_counts_come_from_journal(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Инструменты", status="executing", active_stage="executing")
    events = EventStore(TaskStore(root).directory)
    emit_sequence(events, task_id, [("task.created", None, 0), ("task.started", None, 1)])
    for tool in ("repo_read_file", "repo_read_file", "repo_search"):
        events.emit("tool.call", task_id=task_id, payload={"tool": tool, "ok": True})
    task = task_by_id(root, task_id)
    progress = stages_progress(
        task, events.tail(100), tools=list(events.tail(100)), now=1766501000,
    )
    assert progress.tool_counts is not None
    assert progress.tool_counts.get("repo_read_file") == 2
    assert progress.tool_counts.get("repo_search") == 1
    card = render_task_card(progress, section="card", now=1766501000)
    assert "Чтение файлов — 2" in card
    assert "Поиск по проекту — 1" in card


def test_unknown_metrics_are_explicit_not_zeroed(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Без метрик", status="executing", active_stage="executing")
    events = EventStore(TaskStore(root).directory)
    emit_sequence(events, task_id, [("task.created", None, 0), ("task.started", None, 1)])
    task = task_by_id(root, task_id)
    progress = stages_progress(task, events.tail(100), now=1766501000)
    card = render_task_card(progress, section="card", now=1766501000)
    assert "Нет данных" in card
    assert "0 токенов" not in card
    assert all(agent.model == "Нет данных" for agent in progress.agents)


# ---------------------------------------------------------------------------
# 7. Неопределённый/нечестный прогресс
# ---------------------------------------------------------------------------

def test_indeterminate_progress_is_not_a_fake_percentage(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Неизвестный этап", status="executing", active_stage="mystery")
    events = EventStore(TaskStore(root).directory)
    task = task_by_id(root, task_id)
    progress = stages_progress(task, events.tail(100), now=1766501000)
    # Нет ни одной завершённой стадии с известной оценкой: прогресс не выдаёт
    # фиктивный процент, а показывает «Выполняется».
    assert progress.percent is None
    assert "Выполняется" in render_task_card(progress, section="card", now=1766501000)


# ---------------------------------------------------------------------------
# 8. Параллельные задачи и родитель/дети
# ---------------------------------------------------------------------------

def test_overview_lists_parallel_tasks(tmp_path):
    root = tmp_path / "project"
    first = make_task(root, "GPT-1 архитектурные исправления", status="executing")
    second = make_task(root, "GPT-3 Project Intelligence v2", status="executing")
    board, events, state = make_env(root, FakeAPI(), usage=(), tools=())
    board.show_overview(123, None)
    text = board.api.sends[-1]
    assert "GPT-1" in text and "GPT-3" in text
    assert "Активных" in text
    # Переход к подробностям одной задачи не теряет вторую в общем списке.
    board.show_task(123, None, first)
    assert "GPT-3" in render_task_list(
                [collect_task_progress(task_by_id(root, first), [], now=time.time()),
                 collect_task_progress(task_by_id(root, second), [], now=time.time())],
                now=time.time(), scope="all",
            )


def test_parent_and_child_links_are_shown(tmp_path):
    root = tmp_path / "project"
    parent_id = make_task(root, "Родитель", status="executing")
    child_id = make_task(root, "Дочерняя", status="executing")
    store = TaskStore(root)
    parent = task_by_id(root, parent_id)
    parent["child_task_ids"] = [child_id]
    store.save(parent)
    events = EventStore(TaskStore(root).directory)
    emit_sequence(events, child_id, [("task.created", None, 0), ("task.started", None, 1)])
    child = task_by_id(root, child_id)
    child["parent_task_id"] = parent_id
    store.save(child)
    progress = stages_progress(child, events.tail(100), now=1766501000)
    assert progress.parent_id == parent_id
    assert "Родитель" in render_task_card(progress, section="card", now=1766501000)
    parent_progress = stages_progress(parent, events.tail(100), now=1766501000)
    assert parent_progress.child_ids == (child_id,)
    assert "Подзадачи" in render_task_card(parent_progress, section="card", now=1766501000)


# ---------------------------------------------------------------------------
# 9-11. Ошибки Telegram, throttle, восстановление, дубли событий
# ---------------------------------------------------------------------------

def test_telegram_rate_limit_is_retried_without_duplicate_send(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Rate limit", status="executing", active_stage="executing")
    api = FakeAPI(fail_edit=True)
    board, events, state = make_env(root, api, usage=(), tools=())
    board.show_task(123, None, task_id)
    message_id = state.task_message(123, task_id)
    event = events.emit("task.stage_completed", task_id=task_id, payload={"stage": "executing"})
    board.observe([event])
    assert board.tick(time.time()) == 0
    assert len(api.sends) == 1
    # Повтор через retry_after: успешное редактирование, без нового сообщения.
    api.fail_edit = False
    assert board.tick(time.time() + 31) == 1
    assert len(api.sends) == 1
    assert any(item[0] == message_id for item in api.edits)


def test_throttling_prevents_frequent_edits(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Throttle", status="executing", active_stage="executing")
    api = FakeAPI()
    board, events, state = make_env(
        root, api, usage=(), tools=(), min_task_interval=10, timer_interval=10_000,
    )
    board.show_task(123, None, task_id)
    message_id = state.task_message(123, task_id)
    now = time.time()
    for _ in range(3):
        event = events.emit("tool.call", task_id=task_id, payload={"tool": "repo_read_file", "ok": True})
        board.observe([event])
        board.tick(now)
    assert len(api.edits) == 0
    assert state.task_message(123, task_id) == message_id
    board.tick(now + 11)
    assert len(api.edits) == 1
    assert api.edits[0][0] == message_id


def test_restore_after_restart_edits_existing_card_without_duplicate(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Восстановление", status="executing", active_stage="executing")
    api = FakeAPI()
    state_home = tmp_path / "state"
    board, events, state = make_env(root, api, usage=(), tools=(), state_home=state_home)
    board.show_task(123, None, task_id)
    message_id = state.task_message(123, task_id)
    event = events.emit("task.stage_completed", task_id=task_id, payload={"stage": "executing"})
    board.observe([event])
    board.tick(time.time())
    assert len(api.edits) == 1

    # Имитация перезапуска контроллера: новый объект на том же состоянии/журнале.
    api2 = FakeAPI()
    board2, events2, state2 = make_env(root, api2, usage=(), tools=(), state_home=state_home)
    board2.resume()
    assert len(api2.sends) == 0
    assert any(item[0] == message_id for item in api2.edits)


def test_repeated_event_is_idempotent(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Идемпотентность", status="executing", active_stage="executing")
    api = FakeAPI()
    board, events, state = make_env(root, api, usage=(), tools=())
    board.show_task(123, None, task_id)
    event = events.emit("task.stage_completed", task_id=task_id, payload={"stage": "executing"})
    board.observe([event])
    board.tick(time.time())
    first_edits = len(api.edits)
    board.observe([event])  # повторно
    board.tick(time.time())
    assert len(api.edits) == first_edits
    assert len(api.sends) == 1


# ---------------------------------------------------------------------------
# 12. Утечка секретов
# ---------------------------------------------------------------------------

def test_secrets_are_redacted_from_card(tmp_path):
    root = tmp_path / "project"
    secret = "sk-SECRET_TOKEN_123"
    task_id = make_task(
        root, "Секреты", status="executing", active_stage="executing",
        execution_report=f"Готово, ключ {secret} удалён.",
    )
    api = FakeAPI()
    board, events, state = make_env(root, api, usage=(), tools=())
    board.show_task(123, None, task_id)
    card = api.sends[-1]
    assert secret not in card
    final_task = dict(task_by_id(root, task_id))
    final_task["status"] = "reviewed"
    final_task["execution_report"] = f"Готово, ключ {secret} удалён."
    final_progress = collect_task_progress(
        final_task, board._events_by_task.get(task_id, []), now=time.time(),
    )
    final_card = render_task_card(final_progress, section="card", now=time.time())
    assert secret not in final_card
    assert "[скрыто]" in final_card


def test_controller_callback_uses_progress_section(tmp_path):
    from ai_team.telegram_controller import BOT_COMMANDS, Controller

    assert ("progress", "Карточки и этапы активных задач в реальном времени") in BOT_COMMANDS
    root = tmp_path / "project"
    task_id = make_task(root, "Callback", status="executing", active_stage="executing")
    api = FakeAPI()
    board, events, state = make_env(root, api, usage=(), tools=())
    board.show_task(123, None, task_id)
    controller = object.__new__(Controller)
    controller.api = api
    controller.progress = board
    controller.owner_id = 123
    controller.handle_callback({
        "id": "cb1",
        "data": f"progress:task:{task_id}:details",
        "message": {"message_id": 500},
    }, 123)
    assert api.edits
    assert "РЕЗУЛЬТАТ" in api.edits[-1][1].upper()
    controller.handle_callback({
        "id": "cb2",
        "data": f"progress:task:{task_id}:stages",
        "message": {"message_id": 500},
    }, 123)
    assert "ЭТАП" in api.edits[-1][1].upper()

# ---------------------------------------------------------------------------
# 13-14. Итоги, ошибки, паузы, поздние события и сохранение прогресса
# ---------------------------------------------------------------------------

def test_final_card_includes_result_tests_pr_and_checkpoint(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(
        root, "Итоговая задача", status="reviewed", active_stage="done",
        execution_report="Реализовано изменение и проверено локально.",
        review_report="REVIEW_VERDICT: PASS",
        tester_status="pass",
        tester_checks=[{"result": "pass"}, {"result": "pass"}, {"result": "fail"}],
        tester_findings=[{"error": "мелочь"}],
        pr_url="https://github.com/zigzag523/ai-team/pull/321",
    )
    events = EventStore(TaskStore(root).directory)
    emit_sequence(events, task_id, [
        ("task.created", None, 0), ("task.started", None, 1),
        ("task.stage_started", "planning", 2), ("task.stage_completed", "planning", 3),
        ("task.stage_started", "executing", 4), ("task.stage_completed", "executing", 5),
        ("task.completed", None, 6),
    ])
    api = FakeAPI()
    board, events, state = make_env(root, api, usage=(), tools=())
    board.show_task(123, None, task_id)
    text = api.sends[-1]
    assert "ИТОГ ВЫПОЛНЕНИЯ ЗАДАЧИ" in text
    assert "Реализовано изменение и проверено локально." in text
    assert "PR: https://github.com/zigzag523/ai-team/pull/321" in text
    assert "Тесты: Статус тестирования: pass" in text
    assert "Checkpoint:" in text
    assert "Продолжить: не требуется" in text
    assert "Выполняется" not in text


def test_error_card_reports_stage_checkpoint_and_resume(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(
        root, "Ошибочная задача", status="execution_failed", active_stage="executing",
        execution_report="Тесты упали: ожидалось 3, получено 2.",
    )
    events = EventStore(TaskStore(root).directory)
    emit_sequence(events, task_id, [
        ("task.created", None, 0), ("task.started", None, 1),
        ("task.stage_started", "executing", 2), ("task.stage_completed", "executing", 3),
    ])
    api = FakeAPI()
    board, events, state = make_env(root, api, usage=(), tools=())
    board.show_task(123, None, task_id)
    text = api.sends[-1]
    assert "ОШИБКА ВЫПОЛНЕНИЯ" in text
    assert "Тесты упали: ожидалось 3, получено 2." in text
    assert "Checkpoint: сохранён" in text
    assert "Продолжить: да, с сохранённого checkpoint" in text


def test_paused_card_is_distinct_from_completion(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(
        root, "Приостановленная задача", status="interrupted", active_stage="executing",
        execution_report="Частичный результат сохранён.",
        pause_requested=True,
    )
    events = EventStore(TaskStore(root).directory)
    emit_sequence(events, task_id, [
        ("task.created", None, 0), ("task.started", None, 1),
        ("task.stage_started", "executing", 2),
    ])
    api = FakeAPI()
    board, events, state = make_env(root, api, usage=(), tools=())
    board.show_task(123, None, task_id)
    text = api.sends[-1]
    assert "ПАУЗА / ЧАСТИЧНЫЙ РЕЗУЛЬТАТ" in text
    assert "Частичный результат сохранён." in text
    assert "Продолжить: да, после контрольной точки" in text


def test_late_event_does_not_lower_high_water_progress(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Позднее событие", status="executing", active_stage="executing")
    events = EventStore(TaskStore(root).directory)
    base = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
    emit_sequence(events, task_id, [
        ("task.created", None, 0), ("task.started", None, 1),
        ("task.stage_started", "planning", 2), ("task.stage_completed", "planning", 3),
        ("task.stage_started", "executing", 4),
    ])
    task = task_by_id(root, task_id)
    full = stages_progress(task, events.tail(100), now=base.timestamp() + 1000)
    assert full.percent == 75
    # Позднее событие отменяет/переоткрывает этап: итог не должен падать.
    late = [event for event in events.tail(100) if event.get("type") != "task.stage_completed"]
    late.append({
        "id": 9999, "type": "task.stage_started", "at": (base + timedelta(seconds=50)).isoformat(),
        "task_id": task_id, "payload": {"stage": "planning"},
    })
    reduced = stages_progress(
        task, late, now=base.timestamp() + 1000, previous_high_water=full.percent,
    )
    assert reduced.percent == 75
    assert "сохранён предыдущий итог 75%" in reduced.progress_note


def test_out_of_order_stage_completion_is_clamped(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Перепутанные события", status="executing", active_stage="executing")
    events = EventStore(TaskStore(root).directory)
    base = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
    # Сначала завершение, затем старт того же этапа (задержанный поток событий).
    emit_sequence(events, task_id, [
        ("task.stage_completed", "planning", 0),
        ("task.stage_started", "planning", 1),
        ("task.started", None, 2),
        ("task.created", None, 3),
    ])
    task = task_by_id(root, task_id)
    progress = stages_progress(task, events.tail(100), now=base.timestamp() + 1000)
    planning = next(stage for stage in progress.stages if stage.key == "planning")
    assert planning.status in {"completed", "active"}
    assert planning.duration_seconds is None or planning.duration_seconds >= 0
    assert "повторно" in (planning.note or "").lower()
    assert progress.percent is not None


# ---------------------------------------------------------------------------
# BH-03 / QA-71-01: non-dict journal records are skipped, never fatal
# ---------------------------------------------------------------------------

def _journal_event(event_id, *, task_id="0123456789",
                   event_type="task.started", offset=0.0):
    return {"id": event_id, "task_id": task_id, "type": event_type, "at": iso(offset)}


def test_collect_task_progress_skips_non_dict_journal_records():
    task = {"id": "0123456789", "status": "running"}
    valid_before = _journal_event(1, offset=0)
    valid_after = _journal_event(2, offset=30)
    now = 1766558460.0
    expected = collect_task_progress(task, [valid_before, valid_after], now=now)
    actual = collect_task_progress(
        task, [None, 1, "x", [], valid_before, None, valid_after], now=now,
    )
    # The valid records around the bad ones are still counted identically.
    assert actual == expected


def test_collect_task_progress_empty_journal_is_valid():
    progress = collect_task_progress(
        {"id": "0123456789", "status": "running"}, [], now=1766558460.0,
    )
    assert progress.task["id"] == "0123456789"
    assert progress.percent is None
    assert progress.agents == []


def test_collect_task_progress_skips_non_dict_usage_and_tool_records():
    task = {"id": "0123456789", "status": "running"}
    usage = {"task_id": "0123456789", "role": "coder", "provider": "p",
             "model": "m", "tokens": 10, "at": iso(0)}
    tool = {"task_id": "0123456789", "role": "coder", "type": "tool.call",
            "tool": "t", "ok": True, "at": iso(1)}
    progress = collect_task_progress(
        task, [],
        usage_events=[None, 1, "x", [], usage],
        tool_events=[None, 2, "y", [], tool],
        now=1766558460.0,
    )
    agent = next(item for item in progress.agents if item.role == "coder")
    assert agent.tokens == 10
    assert agent.tool_calls == 1


def test_progress_board_observe_skips_non_dict_records(tmp_path):
    board, _events, _state = make_env(tmp_path, FakeAPI())
    valid = _journal_event(7, offset=0)
    board.observe([None, 1, "x", [], valid])
    assert board._events_by_task.get("0123456789") == [valid]
    # A later batch containing only bad records must not drop the valid event.
    board.observe([None, "x", []])
    assert board._events_by_task.get("0123456789") == [valid]


class _BatchEvents:
    """Event-store double: fixed batches, then stops the drain loop."""

    def __init__(self, board, batches):
        self.board = board
        self.batches = batches
        self.calls = 0

    def tail(self, limit=500):
        return []

    def read_events(self, cursor, limit=200):
        batch = self.batches[min(self.calls, len(self.batches) - 1)]
        self.calls += 1
        if self.calls >= len(self.batches):
            self.board._stop.set()
        return batch


def test_progress_board_drain_skips_non_dict_and_keeps_valid(tmp_path):
    board, _events, _state = make_env(tmp_path, FakeAPI())
    valid = _journal_event(9, offset=0)
    board.events = _BatchEvents(board, [[None, 1, "x", [], valid], []])
    board._drain()
    assert board._cursor == 9
    assert board._events_by_task["0123456789"] == [valid]


BAD_JOURNAL_ENTRIES = [None, 1, "x", [], [1, 2], 3.5, True]


@pytest.mark.parametrize("bad", BAD_JOURNAL_ENTRIES)
def test_collect_task_progress_skips_each_bad_journal_entry_type(bad):
    task = {"id": "0123456789", "status": "running"}
    valid = [_journal_event(1, offset=0), _journal_event(2, offset=30)]
    now = 1766558460.0
    expected = collect_task_progress(task, valid, now=now)
    for journal in ([bad, *valid], [*valid, bad], [valid[0], bad, valid[1]]):
        actual = collect_task_progress(task, journal, now=now)
        assert actual == expected, f"bad entry of type {type(bad).__name__} changed the result"


@pytest.mark.parametrize("bad", BAD_JOURNAL_ENTRIES)
def test_collect_task_progress_counts_valid_after_bad_journal_rows(bad):
    task = {"id": "0123456789", "status": "running"}
    started = _journal_event(1, event_type="task.started", offset=0)
    tool = _journal_event(2, event_type="tool.call", offset=10)
    completed = _journal_event(3, event_type="task.completed", offset=20)
    now = 1766558460.0
    clean = collect_task_progress(task, [started, tool, completed], now=now)
    dirty = collect_task_progress(
        task, [bad, started, bad, tool, bad, completed], now=now,
    )
    # Valid records before, between and after the junk are counted identically.
    assert dirty == clean


def test_collect_task_progress_all_journal_entries_invalid_returns_valid_progress():
    task = {"id": "0123456789", "status": "running"}
    now = 1766558460.0
    expected = collect_task_progress(task, [], now=now)
    actual = collect_task_progress(task, BAD_JOURNAL_ENTRIES, now=now)
    assert actual == expected


def test_collect_task_progress_interleaved_non_dict_usage_and_tool_records():
    task = {"id": "0123456789", "status": "running"}
    usage_clean = [
        {"task_id": "0123456789", "role": "coder", "provider": "p", "model": "m",
         "tokens": 10, "at": iso(0)},
        {"task_id": "0123456789", "role": "coder", "provider": "p", "model": "m",
         "tokens": 5, "at": iso(5)},
    ]
    tool_clean = [
        {"task_id": "0123456789", "role": "coder", "type": "tool.call",
         "tool": "t1", "ok": True, "at": iso(1)},
        {"task_id": "0123456789", "role": "coder", "type": "tool.call",
         "tool": "t2", "ok": True, "at": iso(2)},
    ]
    now = 1766558460.0
    expected = collect_task_progress(
        task, [], usage_events=usage_clean, tool_events=tool_clean, now=now,
    )
    actual = collect_task_progress(
        task, [],
        usage_events=[None, usage_clean[0], "x", usage_clean[1], []],
        tool_events=[1, tool_clean[0], [], tool_clean[1], "y"],
        now=now,
    )
    assert actual == expected


@pytest.mark.parametrize("bad_id", [{"a": 1}, [1], {"nested": [2]}, True])
def test_collect_task_progress_skips_non_scalar_journal_ids(bad_id):
    task = {"id": "0123456789", "status": "running"}
    valid = [_journal_event(1, offset=0), _journal_event(2, offset=30)]
    now = 1766558460.0
    expected = collect_task_progress(task, valid, now=now)
    malformed = {"id": bad_id, "task_id": "0123456789",
                 "type": "task.started", "at": iso(15)}
    actual = collect_task_progress(task, [malformed, *valid], now=now)
    assert actual == expected


def test_progress_board_load_initial_events_skips_non_scalar_journal_ids(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    store = TaskStore(root)
    task = store.create("Тест", "x", baseline_paths=["."])
    task_id = task["id"]
    events = EventStore(TaskStore(root).directory)
    malformed = {"id": {"a": 1}, "task_id": task_id,
                 "type": "task.started", "at": iso(0)}
    valid = _journal_event(5, task_id=task_id, offset=0)
    events.path.write_text(
        json.dumps(malformed) + "\n" + json.dumps(valid) + "\n",
        encoding="utf-8",
    )
    board, _events, _state = make_env(tmp_path, FakeAPI(), events=events)
    assert board._events_by_task.get(task_id) == [valid]
    assert board._cursor == 5


@pytest.mark.parametrize("bad_id", [3.5, 4.5])
def test_collect_task_progress_rejects_non_integral_float_ids(bad_id):
    """BH-12: a non-integral float id must not truncate onto a real id (3.5 -> 3)."""
    task = {"id": "0123456789", "status": "running"}
    clean = [_journal_event(3, offset=0), _journal_event(4, offset=30)]
    now = 1766558460.0
    expected = collect_task_progress(task, clean, now=now)
    malformed = {"id": bad_id, "task_id": "0123456789",
                 "type": "task.completed", "at": iso(10)}
    actual = collect_task_progress(task, [malformed, *clean], now=now)
    assert actual == expected


def test_collect_task_progress_accepts_integral_float_ids():
    """3.0 is unambiguous and must keep working next to integer ids."""
    task = {"id": "0123456789", "status": "running"}
    as_int = [_journal_event(3, offset=0), _journal_event(4, offset=30)]
    as_float = [{**event, "id": float(event["id"])} for event in as_int]
    now = 1766558460.0
    assert collect_task_progress(task, as_float, now=now) == collect_task_progress(
        task, as_int, now=now
    )


def test_progress_board_observe_rejects_non_integral_float_ids(tmp_path):
    board, _events, _state = make_env(tmp_path, FakeAPI())
    valid = _journal_event(7, offset=0)
    malformed = {"id": 3.5, "task_id": "0123456789",
                 "type": "task.started", "at": iso(0)}
    board.observe([malformed, valid])
    assert board._events_by_task.get("0123456789") == [valid]


@pytest.mark.parametrize("bad_id", [3.5, 4.5])
def test_progress_board_rejects_non_integral_float_ids(tmp_path, bad_id):
    root = tmp_path / "proj"
    root.mkdir()
    store = TaskStore(root)
    task = store.create("Тест", "x", baseline_paths=["."])
    task_id = task["id"]
    events = EventStore(TaskStore(root).directory)
    malformed = {"id": bad_id, "task_id": task_id,
                 "type": "task.started", "at": iso(0)}
    valid = _journal_event(5, task_id=task_id, offset=0)
    events.path.write_text(
        json.dumps(malformed) + "\n" + json.dumps(valid) + "\n",
        encoding="utf-8",
    )
    board, _events, _state = make_env(tmp_path, FakeAPI(), events=events)
    assert board._events_by_task.get(task_id) == [valid]
    assert board._cursor == 5


# BH-12 edge cases: 0.5 and -1.5 truncate onto real ids (0 and -1), NaN and
# inf are non-finite.  None of them may be coerced into the journal ids.
EDGE_FLOAT_IDS = [0.5, -1.5, float("nan"), float("inf")]


@pytest.mark.parametrize("bad_id", EDGE_FLOAT_IDS)
def test_collect_task_progress_rejects_edge_float_ids(bad_id):
    task = {"id": "0123456789", "status": "running"}
    clean = [_journal_event(3, offset=0), _journal_event(4, offset=30)]
    now = 1766558460.0
    expected = collect_task_progress(task, clean, now=now)
    malformed = {"id": bad_id, "task_id": "0123456789",
                 "type": "task.completed", "at": iso(10)}
    actual = collect_task_progress(task, [malformed, *clean], now=now)
    assert actual == expected


@pytest.mark.parametrize("bad_id", EDGE_FLOAT_IDS)
def test_progress_board_observe_rejects_edge_float_ids(tmp_path, bad_id):
    board, _events, _state = make_env(tmp_path, FakeAPI())
    valid = _journal_event(7, offset=0)
    malformed = {"id": bad_id, "task_id": "0123456789",
                 "type": "task.started", "at": iso(0)}
    board.observe([malformed, valid])
    assert board._events_by_task.get("0123456789") == [valid]
    assert board._cursor == 7


@pytest.mark.parametrize("bad_id", EDGE_FLOAT_IDS)
def test_progress_board_rejects_edge_float_ids(tmp_path, bad_id):
    root = tmp_path / "proj"
    root.mkdir()
    store = TaskStore(root)
    task = store.create("Тест", "x", baseline_paths=["."])
    task_id = task["id"]
    events = EventStore(TaskStore(root).directory)
    malformed = {"id": bad_id, "task_id": task_id,
                 "type": "task.started", "at": iso(0)}
    valid = _journal_event(5, task_id=task_id, offset=0)
    events.path.write_text(
        json.dumps(malformed) + "\n" + json.dumps(valid) + "\n",
        encoding="utf-8",
    )
    board, _events, _state = make_env(tmp_path, FakeAPI(), events=events)
    assert board._events_by_task.get(task_id) == [valid]
    assert board._cursor == 5
