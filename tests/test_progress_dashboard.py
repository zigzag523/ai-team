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
    STAGE_ORDER,
    ProgressBoard,
    ProgressStateStore,
    collect_task_progress,
    render_task_card,
    render_task_list,
    render_overview,
)
from ai_team.runtime_monitor import EventStore
from ai_team.task_store import TaskStore
from ai_team.telegram_controller import Controller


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
    def __init__(self, *, fail_edit: bool = False, retry_after: float = 30.0,
                 not_found_ids: set[int] | None = None):
        self.sends: list[str] = []
        self.edits: list[tuple[int, str]] = []
        self.messages = 100
        self.fail_edit = fail_edit
        self.retry_after = retry_after
        self.not_found_ids = set(not_found_ids or ())

    def send(self, chat_id: int, text: str, keyboard=None) -> dict:
        self.messages += 1
        self.sends.append(text)
        return {"message_id": self.messages}

    def edit(self, chat_id: int, message_id: int, text: str, keyboard=None) -> None:
        if message_id in self.not_found_ids:
            raise RuntimeError("message to edit not found")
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


def latest_text(api: FakeAPI) -> str:
    if api.edits:
        return api.edits[-1][1]
    return api.sends[-1]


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


def test_late_stage_start_after_completion_is_ignored(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Поздний старт", status="reviewed", active_stage="executing")
    events = EventStore(TaskStore(root).directory)
    specs = [("task.created", None, 0), ("task.started", None, 1)]
    for index, key in enumerate(STAGE_ORDER):
        specs.append(("task.stage_started", key, 2 + index * 2))
        specs.append(("task.stage_completed", key, 3 + index * 2))
    specs.append(("task.completed", None, 100))
    specs.append(("task.stage_started", "intake", 101))
    specs.append(("task.paused", None, 102))
    emit_sequence(events, task_id, specs)
    base = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc).timestamp()
    task = task_by_id(root, task_id)
    progress = stages_progress(task, events.tail(100), now=base + 1000)
    assert progress.outcome == "completed"
    assert progress.ignored_late_events == 2
    assert progress.paused_at is None
    assert all(stage.status != "active" for stage in progress.stages)
    assert progress.percent == 100
    # Поздние события не продлевают время завершённой задачи.
    assert progress.total_seconds is not None
    assert 95 <= progress.total_seconds <= 101, progress.total_seconds
    card = render_task_card(progress, section="stages", now=base + 1000)
    assert "Поздние события после завершения игнорированы: 2" in card
    assert "Выполняется · Получение задания" not in card


def test_final_card_shows_pause_and_recovery_history(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(
        root, "Пауза и восстановление", status="reviewed", active_stage="executing"
    )
    events = EventStore(TaskStore(root).directory)
    specs = [("task.created", None, 0), ("task.started", None, 1)]
    for index, key in enumerate(("intake", "planning")):
        specs.append(("task.stage_started", key, 2 + index * 2))
        specs.append(("task.stage_completed", key, 3 + index * 2))
    specs.append(("task.paused", None, 50))
    specs.append(("task.resumed", None, 60))
    specs.append(("task.completed", None, 100))
    emit_sequence(events, task_id, specs)
    base = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc).timestamp()
    task = task_by_id(root, task_id)
    progress = stages_progress(task, events.tail(100), now=base + 1000)
    assert progress.pause_events == 1
    assert progress.resume_events == 1
    assert progress.last_paused_at == base + 50
    assert progress.last_resumed_at == base + 60
    stages_card = render_task_card(progress, section="stages", now=base + 1000)
    assert "⏸ Было пауз: 1" in stages_card
    assert "🔄 Восстановлено: 1" in stages_card
    final = render_task_card(progress, section="card", now=base + 1000)
    assert "⏸/🔄 Пауза и восстановление:" in final
    assert "пауз: 1 · восстановлений: 1" in final
    assert "последняя пауза: 12:00:50" in final
    assert "последнее восстановление: 12:01:00" in final


# ---------------------------------------------------------------------------
# 12. Реальные метрики: паузы, вложенные tool_calls, родитель/дети
# ---------------------------------------------------------------------------

def test_paused_task_does_not_count_pause_as_work(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Пауза", status="interrupted", active_stage="executing",
                        pause_requested=True)
    events = EventStore(TaskStore(root).directory)
    base = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
    emit_sequence(events, task_id, [
        ("task.created", None, 0), ("task.started", None, 10),
        ("task.stage_started", "executing", 20), ("task.paused", None, 30),
    ])
    now = base.timestamp() + 3600
    progress = stages_progress(task_by_id(root, task_id), events.tail(100), now=now)
    assert progress.total_seconds is not None
    assert progress.total_seconds < 120, progress.total_seconds
    assert progress.elapsed_at <= base.timestamp() + 31
    card = render_task_card(progress, section="card", now=now)
    assert "00:20" in card
    assert "01:00:00" not in card
    assert "📍 Пауза на этапе:" in card
    assert "Пауза с: 12:00:30" in card
    assert "Выполнение изменений" in card
    assert "00:10" in card


def test_nested_tool_history_counts_each_call_and_errors(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Инструменты", status="executing", active_stage="executing")
    events = EventStore(TaskStore(root).directory)
    emit_sequence(events, task_id, [("task.created", None, 0), ("task.started", None, 1)])
    nested = [
        {"id": 1, "type": "tool_calls", "task_id": task_id, "at": iso(2),
         "event": "tool_calls",
         "calls": [
             {"id": "a", "tool": "read_file", "ok": True, "duration_ms": 10},
             {"id": "b", "tool": "read_file", "ok": True, "duration_ms": 20},
         ]},
        {"id": 2, "type": "tool_calls", "task_id": task_id, "at": iso(3),
         "event": "tool_calls",
         "calls": [{"id": "c", "tool": "run_tests", "ok": False,
                    "error_kind": "exit", "duration_ms": 30}]},
        {"id": 3, "type": "tool_calls", "task_id": task_id, "at": iso(4),
         "event": "tool_calls",
         "calls": [{"id": "d", "tool": "grep", "ok": "false",
                    "error_kind": "exit", "duration_ms": 5}]},
    ]
    base = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc).timestamp()
    task = task_by_id(root, task_id)
    progress = stages_progress(task, events.tail(100), tools=nested, now=base + 100)
    assert progress.tool_counts == {"read_file": 2, "run_tests": 1, "grep": 1}
    assert any("run_tests" in note and "ошибка" in note for note in progress.tool_errors)
    assert any("grep" in note and "ошибка" in note for note in progress.tool_errors)
    card = render_task_card(progress, section="card", now=base + 100)
    assert "Ошибки инструментов" in card
    assert "run_tests" in card


def test_tool_error_is_redacted(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Утечка", status="executing", active_stage="executing")
    events = EventStore(TaskStore(root).directory)
    emit_sequence(events, task_id, [("task.created", None, 0), ("task.started", None, 1)])
    nested = [{
        "id": 1, "type": "tool_calls", "task_id": task_id, "at": iso(2),
        "event": "tool_calls",
        "calls": [{"tool": "deploy", "ok": False,
                   "error_kind": "Authorization: Bearer supersecretvalue12345"}],
    }]
    base = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc).timestamp()
    task = task_by_id(root, task_id)
    progress = stages_progress(task, events.tail(100), tools=nested, now=base + 100)
    card = render_task_card(progress, section="card", now=base + 100)
    assert "ошибка инструмента deploy" in card
    assert "supersecretvalue12345" not in card


def test_malformed_nested_tool_event_is_ignored(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Битый инструмент", status="executing",
                        active_stage="executing")
    events = EventStore(TaskStore(root).directory)
    emit_sequence(events, task_id, [("task.created", None, 0), ("task.started", None, 1)])
    nested = [
        {"id": 1, "type": "tool_calls", "task_id": task_id, "at": iso(2),
         "event": "tool_calls",
         "calls": ["not-a-dict", {"tool": "", "ok": True},
                   {"tool": "read_file", "ok": True}]},
        {"id": 2, "type": "tool_calls", "task_id": task_id, "at": iso(3),
         "event": "tool_calls",
         "calls": [{"ok": True}]},
    ]
    base = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc).timestamp()
    task = task_by_id(root, task_id)
    progress = stages_progress(task, events.tail(100), tools=nested, now=base + 100)
    assert progress.tool_counts == {"read_file": 1}


def test_nested_tool_history_does_not_double_count_research_summary(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Исследование", status="executing", active_stage="executing")
    events = EventStore(TaskStore(root).directory)
    emit_sequence(events, task_id, [("task.created", None, 0), ("task.started", None, 1)])
    task = task_by_id(root, task_id)
    task["execution_research"] = {
        "status": "final", "at": iso(2), "iterations": 1, "calls": 2,
        "tools_used": ["read_file"], "text": "ok",
        "identity": {"provider": "fake", "model": "fake-model"},
    }
    TaskStore(root).save(task)
    nested = [{
        "id": 1, "type": "tool_calls", "task_id": task_id, "at": iso(2),
        "event": "tool_calls",
        "calls": [
            {"id": "a", "tool": "read_file", "ok": True, "duration_ms": 10},
            {"id": "b", "tool": "read_file", "ok": True, "duration_ms": 20},
        ],
    }]
    task = task_by_id(root, task_id)
    base = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc).timestamp()
    progress = stages_progress(task, events.tail(100), tools=nested, now=base + 100)
    # Сохранённый research summary описывает те же 2 вызова, что и вложенный
    # tool_calls; они не должны складываться в 4.
    assert progress.tool_counts == {"read_file": 2}


# ---------------------------------------------------------------------------
# 13. Родитель/дети в обзоре и дубли событий
# ---------------------------------------------------------------------------

def test_overview_shows_parent_child_completion(tmp_path):
    root = tmp_path / "project"
    parent = make_task(root, "Родитель", status="executing", active_stage="executing")
    child = make_task(root, "Внук", status="executing", active_stage="executing")
    store = TaskStore(root)
    parent_task = task_by_id(root, parent)
    parent_task["child_task_ids"] = [child]
    store.save(parent_task)
    events = EventStore(TaskStore(root).directory)
    for tid, specs in (
        (parent, [("task.created", None, 0), ("task.started", None, 1),
                  ("task.stage_started", "executing", 2)]),
        (child, [("task.created", None, 0), ("task.started", None, 1),
                 ("task.stage_started", "executing", 2)]),
    ):
        emit_sequence(events, tid, specs)
    api = FakeAPI()
    board, _, _ = make_env(root, api, usage=(), tools=())
    board.show_overview(123)
    assert "0/1" in api.sends[-1]
    child_task = task_by_id(root, child)
    child_task["status"] = "reviewed"
    store.save(child_task)
    board._task_cache = None
    board.show_overview(123)
    text = latest_text(api)
    assert "1/1" in text


def test_duplicate_old_event_id_is_ignored(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Дубли", status="executing", active_stage="executing")
    events = EventStore(TaskStore(root).directory)
    base = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
    specs = [
        ("task.created", None, 0), ("task.started", None, 1),
        ("task.stage_started", "intake", 2), ("task.stage_completed", "intake", 3),
        ("task.stage_started", "executing", 4), ("task.stage_completed", "executing", 5),
    ]
    for offset in range(6, 30):
        specs.append(("task.stage_started", "executing", offset))
    emit_sequence(events, task_id, specs)
    api = FakeAPI()
    fixed_now = base.timestamp() + 1000
    board, _, state = make_env(root, api, usage=(), tools=(), clock=lambda: fixed_now)
    board.show_task(123, None, task_id)
    message_id = state.task_message(123, task_id)
    # Событие старше последних 20 записей: старая реализация снова добавило
    # бы его и отредактировало карточку; новое должно его проигнорировать.
    old = next(event for event in events.tail(1000) if event.get("id") == 3)
    board.observe([old])
    assert board.show_task(123, message_id, task_id, force=False) == "unchanged"
    assert api.edits == []


def test_deleted_task_message_is_replaced(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Удалённое сообщение", status="executing",
                        active_stage="executing")
    api = FakeAPI(not_found_ids={101})
    board, _, state = make_env(root, api, usage=(), tools=())
    board.show_task(123, None, task_id)
    assert state.task_message(123, task_id) == 101
    api.not_found_ids.add(101)
    api.sends.clear()
    api.edits.clear()
    assert board.show_task(123, 101, task_id, force=True) == "sent"
    assert len(api.sends) == 1
    assert api.edits == []
    assert state.task_message(123, task_id) == 102
    assert "Удалённое сообщение" in api.sends[-1]


def test_missing_task_shows_actionable_message(tmp_path):
    root = tmp_path / "project"
    make_task(root, "Есть задача", status="executing")
    api = FakeAPI()
    board, _, _ = make_env(root, api, usage=(), tools=())
    assert board.show_task(123, None, "does-not-exist") == "missing"
    assert "Задача не найдена" in api.sends[-1]


def test_missing_task_with_message_is_edited(tmp_path):
    root = tmp_path / "project"
    make_task(root, "Есть задача", status="executing")
    api = FakeAPI()
    board, _, _ = make_env(root, api, usage=(), tools=())
    assert board.show_task(123, 500, "does-not-exist") == "missing"
    assert api.edits == [(500, "Задача не найдена. Проверьте ID или используйте /progress.")]
    assert api.sends == []


def test_missing_task_deleted_message_is_replaced(tmp_path):
    root = tmp_path / "project"
    make_task(root, "Есть задача", status="executing")
    api = FakeAPI(not_found_ids={500})
    board, _, _ = make_env(root, api, usage=(), tools=())
    assert board.show_task(123, 500, "does-not-exist") == "missing"
    assert len(api.sends) == 1
    assert "Задача не найдена" in api.sends[-1]


# ---------------------------------------------------------------------------
# 14. Авторизация и лимиты Telegram
# ---------------------------------------------------------------------------

def test_progress_callbacks_require_owner_and_private_chat():
    controller = object.__new__(Controller)
    controller.owner_id = 123
    ok, chat = controller.authorized({
        "callback_query": {"from": {"id": 999},
                           "message": {"chat": {"id": 123, "type": "private"}}},
    })
    assert not ok and chat is None
    ok, chat = controller.authorized({
        "message": {"from": {"id": 123}, "chat": {"id": -100, "type": "supergroup"}},
    })
    assert not ok and chat is None
    ok, chat = controller.authorized({
        "message": {"from": {"id": 123}, "chat": {"id": 123, "type": "private"}},
    })
    assert ok and chat == 123
    ok, chat = controller.authorized({
        "callback_query": {"from": {"id": 123},
                           "message": {"chat": {"id": 123, "type": "private"}}},
    })
    assert ok and chat == 123


def test_task_card_and_lists_are_within_telegram_limit(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Длинная задача", status="executing",
                        active_stage="executing", execution_report="x" * 5000)
    events = EventStore(TaskStore(root).directory)
    emit_sequence(events, task_id, [("task.created", None, 0), ("task.started", None, 1)])
    api = FakeAPI()
    board, _, _ = make_env(root, api, usage=(), tools=())
    board.show_task(123, None, task_id)
    assert len(latest_text(api)) <= 3800
    for index in range(20):
        make_task(root, f"Длинная задача {index} " + "y" * 120, status="executing")
    board.show_task_list(123, None, "all")
    assert len(latest_text(api)) <= 3800
    for index in range(8):
        make_task(root, f"Очень длинная задача {index} " + "z" * 150, status="executing")
    board.show_overview(123)
    assert len(latest_text(api)) <= 3800


@pytest.mark.parametrize("status,label", [
    ("quota_paused", "Пауза квоты"),
    ("router_paused", "Пауза маршрутизатора"),
])
def test_pause_reason_is_shown(tmp_path, status, label):
    root = tmp_path / "project"
    task_id = make_task(root, "Пауза", status=status, active_stage="executing",
                        pause_requested=True)
    events = EventStore(TaskStore(root).directory)
    emit_sequence(events, task_id, [
        ("task.created", None, 0), ("task.started", None, 1),
        ("task.paused", None, 2),
    ])
    api = FakeAPI()
    board, _, _ = make_env(root, api, usage=(), tools=())
    board.show_task(123, None, task_id)
    text = api.sends[-1]
    assert label in text
    assert "продолжение требует контрольной точки" in text


def test_usage_model_and_tokens_are_shown(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Модель", status="executing", active_stage="executing")
    events = EventStore(TaskStore(root).directory)
    emit_sequence(events, task_id, [("task.created", None, 0), ("task.started", None, 1)])
    usage = [{
        "id": "1", "status": "success", "at": iso(2), "task_id": task_id,
        "role": "coder", "provider": "fake-provider", "model": "fake-model",
        "tokens": 1234, "cached_tokens": 100,
    }]
    base = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc).timestamp()
    task = task_by_id(root, task_id)
    progress = stages_progress(task, events.tail(100), usage=usage, now=base + 100)
    agents = render_task_card(progress, section="agents", now=base + 100)
    assert "fake-model" in agents
    assert "fake-provider" in agents
    assert "1 234" in agents or "1234" in agents
    card = render_task_card(progress, section="card", now=base + 100)
    assert "fake-model" in card


def test_manual_reviewed_without_auto_pipeline_complete_is_final_100(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Ручная задача", status="reviewed")
    events = EventStore(TaskStore(root).directory)
    progress = stages_progress(task_by_id(root, task_id), events.tail(100), now=1766501200)
    assert progress.outcome == "completed"
    assert progress.is_final is True
    assert progress.percent == 100
    assert "Все этапы завершены" in progress.progress_note
    done = next(stage for stage in progress.stages if stage.key == "done")
    assert done.status == "completed"


def test_planned_auto_task_does_not_claim_100_percent_or_intake(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(
        root, "Запланированная задача", status="planned",
        auto_pipeline=True, plan="## План\n- шаг 1\n",
    )
    events = EventStore(TaskStore(root).directory)
    progress = stages_progress(task_by_id(root, task_id), events.tail(100), now=1766501200)
    assert progress.percent is None or progress.percent < 100
    assert "Все этапы завершены" not in progress.progress_note
    assert progress.outcome != "completed"
    card = render_task_card(progress, section="card", now=1766501200)
    assert "📍 Текущий этап: Получение задания" not in card
    assert "Выполнение изменений" in card


def test_malformed_event_id_does_not_crash_dashboard(tmp_path):
    root = tmp_path / "project"
    task_id = make_task(root, "Битый журнал", status="executing", active_stage="execute")
    events = EventStore(TaskStore(root).directory)
    events.emit("task.started", task_id=task_id, payload={})
    with events.path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "id": "not-an-int", "type": "task.stage_completed",
            "task_id": task_id, "at": iso(10), "payload": {"stage": "execute"},
        }, ensure_ascii=False) + "\n")
    progress = stages_progress(task_by_id(root, task_id), events.tail(100), now=1766501200)
    assert progress is not None
    assert task_id in render_task_card(progress, section="card", now=1766501200)


def test_progress_command_with_invalid_id_reports_error_not_overview(tmp_path):
    from ai_team.telegram_controller import Controller

    root = tmp_path / "project"
    root.mkdir()
    api = FakeAPI()
    board, _events, _state = make_env(root, api)
    controller = object.__new__(Controller)
    controller.api = api
    controller.progress = board
    controller.owner_id = 123
    controller.root = root
    controller.pending_new_task = False
    controller.pending_task_search = False
    controller.pending_repo_add = False
    controller.pending_github_token = False
    controller.pending_images = []
    controller.handle_message({"text": "/progress not-a-valid-id"}, 123)
    assert api.sends
    assert "Некорректный ID задачи" in api.sends[-1]
