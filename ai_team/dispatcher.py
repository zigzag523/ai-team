#!/usr/bin/env python3
"""Autonomous Dispatcher for AI Team AUTONOMY 3.0.

The Dispatcher is the long-running worker that keeps tasks moving without the
owner:

- resumes interrupted tasks after crashes (verifying Git state first);
- resumes quota/router-paused tasks as soon as a *free* allowed route exists;
- continues the auto pipeline (plan → execute → review → bounded repair);
- detects orphaned active stages (dead workers) and marks them interrupted
  under the same task lock the orchestrator uses;
- holds a per-task lease while it works, so restarts can never double-run a;
- never executes paid routes automatically and never bypasses Router Policy;
- persists intervention/pause/failure-backoff state across restarts.

Single instance (flock), heartbeats, graceful SIGTERM shutdown.  Exits with
code 3 when another Dispatcher already holds the lock.
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, NamedTuple, Sequence

_TEAM_ROOT = Path(__file__).resolve().parents[1]
if str(_TEAM_ROOT) not in sys.path:
    sys.path.insert(0, str(_TEAM_ROOT))

from ai_team import leases as leases_mod  # noqa: E402
from ai_team.supervision import (  # noqa: E402
    DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
    TASK_ATTENTION_STATUSES,
    DuplicateInstanceError,
    SupervisionError,
    SupervisorStateStore,
    collect_autonomy_status,
    iso_from_ts,
    pid_identity,
    process_matches,
    release_lock,
    supervision_dir,
    try_lock,
    ts_from_iso,
    write_heartbeat,
)
from ai_team.task_store import TaskStore, TaskStoreError  # noqa: E402
from ai_team import process_reaper  # noqa: E402

ORCHESTRATOR_PATH = _TEAM_ROOT / ".codex" / "tools" / "ai_team_orchestrator.py"
DISPATCHER_LOCK = "dispatcher.lock"
# A live-but-stopped lease holder (or a holder whose lease heartbeat is older
# than this window) may be reaped after attribution checks (#166/#182).
DEFAULT_HUNG_HOLDER_SECONDS = 300
DISPATCHER_STATE_FILE = "dispatcher-state.json"

DEFAULT_INTERVAL_SECONDS = 30.0
DEFAULT_POLL_SECONDS = 60
DEFAULT_CHILD_TIMEOUT = 6 * 3600
DEFAULT_MAX_WAIT_HOURS = 1
QUOTA_PROBE_TTL_SECONDS = 60.0
NO_ROUTES_WAIT_SECONDS = 900.0
CODEX_MIN_REMAINING_PERCENT = 20.0
FAILURE_BACKOFF_BASE_SECONDS = 60.0
FAILURE_BACKOFF_MAX_SECONDS = 3600.0

PAUSED_STATUSES = frozenset({"interrupted", "quota_paused", "router_paused"})
CONTINUE_STATUSES = frozenset({"planned", "executed", "reviewed"})
RUNNING_STATUSES = frozenset({"planning", "executing", "reviewing"})

_orchestrator_module: Any = None


class Decision(NamedTuple):
    run: bool
    args: list[str]
    wait: float | None
    reason: str
    intervention: bool = False


def _orchestrator() -> Any:
    """Load the CLI orchestrator once (git helpers live there)."""
    global _orchestrator_module
    if _orchestrator_module is None:
        spec = importlib.util.spec_from_file_location(
            "ai_team_orchestrator_for_dispatcher", ORCHESTRATOR_PATH)
        module = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(module)
        _orchestrator_module = module
    return _orchestrator_module


def dispatcher_state_path(root: Path) -> Path:
    return supervision_dir(root) / DISPATCHER_STATE_FILE


def default_dispatcher_state() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "intervention_notified": {},
        "paused_notified": {},
        "task_failures": {},
    }


def _load_dispatcher_state(root: Path) -> dict[str, Any]:
    from ai_team.supervision import read_json_file
    path = dispatcher_state_path(root)
    if not path.exists():
        return default_dispatcher_state()
    try:
        value = read_json_file(path, None)
    except SupervisionError:
        value = None
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        # Quarantine instead of silently erasing (mirrors SupervisorStateStore):
        # the corrupt copy stays for forensics, a fresh state is rebuilt.
        stamp = int(time.time())
        quarantine = path.parent / f"{DISPATCHER_STATE_FILE}.corrupt-{stamp}"
        suffix = 0
        while quarantine.exists():
            suffix += 1
            quarantine = path.parent / f"{DISPATCHER_STATE_FILE}.corrupt-{stamp}-{suffix}"
        try:
            os.replace(path, quarantine)
        except OSError:
            pass
        return default_dispatcher_state()
    state = default_dispatcher_state()
    for key in ("intervention_notified", "paused_notified", "task_failures"):
        if isinstance(value.get(key), dict):
            state[key] = value[key]
    return state


def _save_dispatcher_state(root: Path, state: dict[str, Any]) -> None:
    from ai_team.supervision import write_json_file
    write_json_file(dispatcher_state_path(root), state)


def _utc_day_wait(now: float) -> float:
    from datetime import datetime, timezone
    moment = datetime.fromtimestamp(now, timezone.utc)
    next_day = moment.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() + 86405
    return max(30.0, next_day - now)


class Dispatcher:
    def __init__(
        self,
        root: Path,
        runner: Callable[[list[str], float], int] | None = None,
        notifier: Any = None,
        quota_probe: Callable[[float], tuple[bool, str, float]] | None = None,
        interval: float = DEFAULT_INTERVAL_SECONDS,
        poll_seconds: int = DEFAULT_POLL_SECONDS,
        child_timeout: int = DEFAULT_CHILD_TIMEOUT,
        max_wait_hours: int = DEFAULT_MAX_WAIT_HOURS,
        codex_bin: str = "codex",
        now: Callable[[], float] = time.time,
    ) -> None:
        self.root = root.expanduser().resolve()
        self.store = TaskStore(self.root)
        self.runner = runner if runner is not None else self._default_runner
        self.notifier = notifier
        self.quota_probe = quota_probe
        self.interval = max(1.0, float(interval))
        self.poll_seconds = max(15, int(poll_seconds))
        self.child_timeout = max(60, int(child_timeout))
        self.max_wait_hours = max(0, int(max_wait_hours))
        self.codex_bin = codex_bin
        self._now = now
        self._lock_stream: Any = None
        self._stop = threading.Event()
        self._child: subprocess.Popen[bytes] | None = None
        self._child_starttime: str | None = None
        self._lease_task: str | None = None
        self._lease_token: str | None = None
        self._lease_context: dict[str, str] | None = None
        self._child_pgid: int | None = None
        self._parent_identity = pid_identity(os.getpid())
        self._heartbeat_stop = threading.Event()
        self._heartbeat_thread: threading.Thread | None = None
        self._quota_cache: tuple[float, tuple[bool, str, float]] | None = None

    # -- locks and lifecycle ------------------------------------------------

    def acquire_instance_lock(self) -> None:
        stream = try_lock(supervision_dir(self.root) / DISPATCHER_LOCK)
        if stream is None:
            raise DuplicateInstanceError(
                "Dispatcher уже запущен; второй экземпляр не создан.")
        self._lock_stream = stream

    def release_instance_lock(self) -> None:
        release_lock(self._lock_stream)
        self._lock_stream = None

    def request_stop(self) -> None:
        self._stop.set()

    def _notify(self, event: str, text: str, min_interval: float | None = None) -> None:
        if self.notifier is None:
            return
        try:
            self.notifier.send(event, text, min_interval)
        except TypeError:
            # Test doubles without the min_interval parameter.
            try:
                self.notifier.send(event, text)
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001 — notifications must never break dispatching
            pass

    def _write_heartbeat(self) -> None:
        try:
            write_heartbeat(self.root, "dispatcher", os.getpid())
        except SupervisionError:
            pass

    def _heartbeat_loop(self) -> None:
        interval = max(1.0, min(DEFAULT_HEARTBEAT_INTERVAL_SECONDS, self.interval))
        while not self._heartbeat_stop.wait(interval):
            self._write_heartbeat()

    # -- quota probe --------------------------------------------------------

    def _probe_quota(self, now: float) -> tuple[bool, str, float]:
        if self.quota_probe is not None:
            return self.quota_probe(now)
        if self._quota_cache is not None:
            checked_at, result = self._quota_cache
            # A backwards clock jump must not resurrect a stale quota answer.
            if 0 <= now - checked_at < QUOTA_PROBE_TTL_SECONDS:
                return result
        try:
            from ai_team.codex_usage import quota_decision, read_codex_usage
            usage = read_codex_usage(self.codex_bin, timeout=15.0)
            allowed, reason = quota_decision(usage, CODEX_MIN_REMAINING_PERCENT)
            delay = 0.0
            if not allowed:
                reset_times = [
                    window.resets_at for window in usage.windows
                    if window.used_percent >= (100.0 - CODEX_MIN_REMAINING_PERCENT)
                    and window.resets_at is not None and window.resets_at > now
                ]
                delay = (max(float(self.poll_seconds), min(reset_times) - now + 5.0)
                         if reset_times else float(self.poll_seconds))
            result = (allowed, reason, delay)
        except Exception as exc:  # noqa: BLE001 — unknown quota must pause, not crash
            result = (False, f"Квота Codex неизвестна: {type(exc).__name__}: {exc}"[:300],
                      float(self.poll_seconds))
        self._quota_cache = (now, result)
        return result

    # -- decision logic ------------------------------------------------------

    def decide(self, item: dict[str, Any], now: float) -> Decision:
        status = item.get("status")
        task_id = str(item.get("id", ""))

        if status in TASK_ATTENTION_STATUSES:
            self._flag_intervention(item, reason=str(status))
            return Decision(False, [], None,
                            f"статус {status} требует вмешательства владельца", True)

        if status in PAUSED_STATUSES:
            stage = str(item.get("pause_stage") or item.get("interrupted_stage") or "")
            # Paid routes (Tooken Club) can never appear here: the Router is
            # free-only, legacy paid task modes are rejected by TaskStore, and
            # resume requires a confirmed free route (see _router_decision).
            if status == "interrupted":
                return Decision(True, ["resume", task_id], 0.0,
                                "проверяемое продолжение после прерывания")
            if status == "quota_paused":
                allowed, reason, delay = self._probe_quota(now)
                if allowed:
                    return Decision(True, ["resume", task_id], 0.0,
                                    f"квота доступна: {reason}"[:200])
                return Decision(False, [], max(15.0, float(delay)),
                                f"квота недоступна: {reason}"[:200])
            if status == "router_paused":
                return self._router_decision(item, now, task_id, stage)

        if (status in CONTINUE_STATUSES and item.get("auto_pipeline")
                and item.get("auto_pipeline_complete") is not True
                and item.get("pause_requested") is not True):
            return Decision(
                True,
                ["watch", task_id, "--poll-seconds", str(self.poll_seconds),
                 "--max-wait-hours", str(self.max_wait_hours)],
                0.0, "автоматический конвейер план → реализация → ревью")
        return Decision(False, [], None, "статус не требует действий диспетчера")

    def _router_decision(self, item: dict[str, Any], now: float, task_id: str,
                         stage: str) -> Decision:
        role = {"plan": "planner", "execute": "coder", "review": "reviewer"}.get(stage)
        if role is None:
            self._flag_intervention(item, reason="unknown-stage")
            return Decision(False, [], None,
                            "не удалось определить роль Router для паузы", True)
        error_text = str(item.get("error", "")).lower()
        if any(x in error_text for x in ("router_stop:tools_denied", "router_stop:planner_denied")):
            return Decision(False, [], None, "Planner: доступ отклонён, нужен ручной повтор", True)
        permanent = (
            "http 402" in error_text
            or "billing" in error_text
            or "router_stop:billing" in error_text
            or "uncertain_result" in error_text
        )
        if permanent:
            self._flag_intervention(item, reason="router-stop")
            return Decision(
                False, [], None,
                "Router остановился по Billing или неопределённому результату; "
                "автоматические повторы запрещены",
                True,
            )
        if any(marker in error_text for marker in (
            "ключ не настроен", "http 401", "http 403", "http 404",
            "router_stop:auth", "router_stop:router_configuration",
        )):
            # Устаревшая ошибка доступа не должна держать задачу в intervention
            # вечно: если владелец починил policy/ключ — безопасно продолжаем.
            try:
                from ai_team.config_health import auth_error_recovered
                recovered = auth_error_recovered(role)
            except Exception:  # noqa: BLE001
                recovered = False
            if not recovered:
                self._flag_intervention(item, reason="route-config")
                return Decision(False, [], None,
                                "маршрут требует исправления ключа/доступа владельцем", True)
            # Recovered authentication does not cancel an active route cooldown.

        if any(marker in error_text for marker in (
            "локальный лимит ai team router",
            "внутренний лимит ai team router",
        )):
            return Decision(False, [], _utc_day_wait(now),
                            "дневной бюджет Router исчерпан; ожидание следующего UTC-дня")
        try:
            from ai_team.router_policy import approved_routes
            routes = approved_routes(role)
        except Exception:  # noqa: BLE001 — policy missing/corrupt: pause, never pay
            routes = []
        if not routes:
            self._notify(
                "no_free_routes",
                f"AI Team: для роли {role} нет подтверждённых бесплатных маршрутов. "
                f"Задача {task_id} поставлена на паузу; добавь бесплатные пары "
                "provider/model в AI Team policy, чтобы работа продолжилась.")
            return Decision(False, [], NO_ROUTES_WAIT_SECONDS,
                            "нет подтверждённых бесплатных маршрутов (задача на паузе)")
        try:
            from ai_team.router_cooldowns import route_retry_at
            retries = [route_retry_at(route["provider"], route["model"], now)
                       for route in routes]
        except Exception:  # noqa: BLE001 — unknown cooldown pauses, never resumes blind
            return Decision(False, [], max(15.0, float(self.poll_seconds)),
                            "не удалось проверить cooldown маршрутов; пауза")
        pending = [stamp for stamp in retries if stamp is not None]
        if len(pending) == len(routes) and pending:
            return Decision(False, [], max(2.0, min(pending) - now + 2.0),
                            "все подтверждённые бесплатные маршруты в cooldown")
        return Decision(True, ["resume", task_id], 0.0,
                        "есть разрешённый бесплатный маршрут")

    # -- intervention / pause / failure bookkeeping --------------------------

    def _flag_intervention(self, item: dict[str, Any], reason: str) -> None:
        task_id = str(item.get("id", ""))
        marker = f"{item.get('status')}:{reason}"
        state = _load_dispatcher_state(self.root)
        if state["intervention_notified"].get(task_id) == marker:
            return
        state["intervention_notified"][task_id] = marker
        _save_dispatcher_state(self.root, state)
        title = str(item.get("title") or task_id)[:80]
        self._notify(
            "intervention_required",
            f"AI Team: задача «{title}» ({task_id}) требует вмешательства: "
            f"{marker}. Автоматическое продолжение остановлено.",
            min_interval=0.0)

    def _router_diagnostic_summary(self, task_id: str) -> str:
        """Read the newest safe Router record for a task; never probe providers."""
        try:
            from ai_team.router_diagnostics import format_error, read_errors
            records = read_errors(task_id=task_id, limit=1)
            if records:
                return format_error(records[0]).replace("\n", " ")[:520]
        except Exception:  # noqa: BLE001 — diagnostics must never block dispatch
            pass
        return ""

    def _notify_pause_once(self, item: dict[str, Any]) -> None:
        task_id = str(item.get("id", ""))
        status = str(item.get("status"))
        state = _load_dispatcher_state(self.root)
        if state["paused_notified"].get(task_id) == status:
            return
        state["paused_notified"][task_id] = status
        _save_dispatcher_state(self.root, state)
        title = str(item.get("title") or task_id)[:80]
        message = (
            f"AI Team: задача «{title}» ({task_id}) поставлена на паузу: {status}. "
            "Она продолжится автоматически, когда появится разрешённый бесплатный маршрут."
        )
        if status == "router_paused":
            diagnostic = self._router_diagnostic_summary(task_id)
            if diagnostic:
                message += "\nДиагностика Router: " + diagnostic
        self._notify("task_paused", message, min_interval=0.0)

    def _failure_backoff(self, state: dict[str, Any], task_id: str,
                         now: float) -> float | None:
        failures = state.get("task_failures")
        if not isinstance(failures, dict):
            return None
        entry = failures.get(task_id)
        if not isinstance(entry, dict):
            return None
        next_retry = ts_from_iso(entry.get("next_retry_at"))
        if next_retry is None:
            return None
        if next_retry > now:
            if next_retry - now > FAILURE_BACKOFF_MAX_SECONDS:
                # A legitimate entry can never lie beyond the max backoff
                # horizon; an absurd future stamp is corruption, not a wait.
                return None
            return next_retry - now
        return None

    def _record_failure(self, state: dict[str, Any], task_id: str, now: float) -> None:
        failures = state.get("task_failures")
        if not isinstance(failures, dict):
            failures = {}
            state["task_failures"] = failures
        entry = failures.get(task_id)
        raw = entry.get("count") if isinstance(entry, dict) else None
        # Persisted state is untrusted input: only a real int count may
        # escalate the backoff; anything else restarts the escalation
        # instead of crashing or silently disabling the delay.
        count = min(raw + 1, 10_000) if type(raw) is int and raw >= 1 else 1
        if count >= 7:  # 60 * 2**6 already exceeds the cap
            delay = FAILURE_BACKOFF_MAX_SECONDS
        else:
            delay = FAILURE_BACKOFF_BASE_SECONDS * (2 ** (count - 1))
        failures[task_id] = {
            "count": count,
            "next_retry_at": iso_from_ts(now + delay),
            "updated_at": iso_from_ts(now),
        }

    def _clear_failure(self, state: dict[str, Any], task_id: str) -> None:
        state.get("task_failures", {}).pop(task_id, None)

    def _cleanup_flags(self, items: list[dict[str, Any]]) -> None:
        """Drop stale per-task flags so alerts follow the task's real status."""
        state = _load_dispatcher_state(self.root)
        statuses = {str(item.get("id")): str(item.get("status")) for item in items}
        changed = False
        for key in ("intervention_notified", "paused_notified"):
            for task_id in list(state[key]):
                status = statuses.get(task_id)
                if status is None:
                    state[key].pop(task_id, None)
                    changed = True
                elif key == "intervention_notified" and status not in (
                        TASK_ATTENTION_STATUSES | PAUSED_STATUSES):
                    state[key].pop(task_id, None)
                    changed = True
                elif key == "paused_notified" and status not in PAUSED_STATUSES:
                    state[key].pop(task_id, None)
                    changed = True
        items_by_id = {str(item.get("id")): item for item in items}
        for task_id in list(state.get("task_failures", {})):
            item = items_by_id.get(task_id)
            status = str(item.get("status")) if item else None
            if status is None:
                state["task_failures"].pop(task_id, None)
                changed = True
                continue
            # Keep the backoff for every actionable status: paused/running and
            # the continue statuses (planned/executed/reviewed). Clearing it
            # for a non-paused actionable task made the dispatcher respawn a
            # persistently failing task in a tight loop (C50r9 follow-up).
            if status not in (PAUSED_STATUSES | RUNNING_STATUSES | CONTINUE_STATUSES):
                state["task_failures"].pop(task_id, None)
                changed = True
            elif status in CONTINUE_STATUSES and item.get("auto_pipeline_complete") is True:
                # Finished pipeline: no retry is useful.
                state["task_failures"].pop(task_id, None)
                changed = True
        if changed:
            _save_dispatcher_state(self.root, state)

    # -- orphaned active stages ----------------------------------------------

    def _hung_holder_window(self) -> float:
        raw = os.environ.get("AI_TEAM_HUNG_HOLDER_SECONDS", "")
        try:
            value = float(raw)
        except ValueError:
            return float(DEFAULT_HUNG_HOLDER_SECONDS)
        return value if value > 0 else float(DEFAULT_HUNG_HOLDER_SECONDS)

    def _reap_hung_lease_holder(self, task_id: str) -> "process_reaper.ReapOutcome | None":
        """Bounded, attribution-safe reaper for a live-but-stalled lease holder (#166/#182).

        The lease owner is the *runner* for spawn-owned leases (v2) or the
        recorded pid for worker-owned/legacy leases. A live runner whose
        dispatcher is gone is never signalled: it may still be working
        (pre-lock ambiguity) — the caller holds and alerts instead. A stopped
        runner cannot work and is reaped. A running runner is reaped only when
        the dispatcher is alive and the heartbeat is stale (the dispatcher is
        the authority on its child) or, for worker-owned leases, when the
        heartbeat is stale (#166/#182).
        """
        lease = leases_mod.read_lease(self.root, task_id)
        if not isinstance(lease, dict):
            return None
        worker = leases_mod.lease_worker(lease)
        if worker is None:
            # Spawn window: no runner attached yet — never signal anything.
            return None
        pid, identity, _pgid = worker
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1 or pid == os.getpid():
            return None
        stat = process_reaper.read_stat(pid)
        if stat is None or stat.state == "Z":
            return None
        if stat.starttime != identity:
            # A recycled PID is not the recorded holder: never signal it.
            return None
        now = self._now()
        heartbeat = ts_from_iso(lease.get("heartbeat_at"))
        stopped = stat.state in {"T", "t"}
        stale = heartbeat is not None and (now - heartbeat) >= self._hung_holder_window()
        parent_alive = process_matches(lease.get("pid"), lease.get("identity"))
        if leases_mod.lease_kind(lease) == "spawn":
            # A live runner with a dead dispatcher may still be working: hold.
            # A stopped runner cannot work -> reap. A running runner is
            # reaped only when the dispatcher is alive and the heartbeat is stale.
            if not (stopped or (stale and parent_alive)):
                return None
        else:
            # Worker-owned (including v1 legacy): historical behaviour.
            if not (stopped or stale):
                return None
        lock_path = leases_mod.task_lock_path(self.root, task_id)
        holders = [holder for holder in process_reaper.lock_holders(lock_path) if holder != pid]
        if holders:
            outcome = process_reaper.ReapOutcome(
                "process", "intervention_required",
                f"task lock held by another process {sorted(holders)}",
            )
            self._notify(
                "hung_holder",
                f"AI Team: задача {task_id} ({lease.get('stage') or '—'}) удерживается "
                f"процессом {pid}, но lock держит {sorted(holders)}; вмешательство требуется.",
            )
            return outcome
        outcome = process_reaper.reap_process(
            pid, expected_starttime=identity, grace=3.0, kill_grace=2.0,
        )
        if outcome.success:
            leases_mod.release_recorded_lease(self.root, task_id, lease)
        else:
            self._notify(
                "hung_holder",
                f"AI Team: задача {task_id}: процесс {pid} не удалось снять "
                f"({outcome.outcome}: {outcome.reason}); lease оставлен, вмешательство требуется.",
            )
        return outcome

    def _handle_active_stage(self, item: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Return ("busy"|"changed"|"ready", item). Marks orphaned stages interrupted.

        Ambiguity is never an interruption: a lease with a live-but-unrecorded
        runner (or a fresh spawn window) holds the task and raises one alert.
        """
        task_id = str(item["id"])
        try:
            state = leases_mod.lease_state(self.root, task_id)
            if state == "ambiguous":
                self._notify(
                    "ambiguous_lease",
                    f"AI Team: lease задачи {task_id} неоднозначен (возможен живой "
                    "runner до захвата lock); автоматический перезапуск приостановлен, "
                    "чтобы не создать дубликат. Проверьте процесс вручную.",
                    min_interval=3600.0,
                )
                return "busy", item
            lease = leases_mod.read_lease(self.root, task_id)
            if (state == "active" and isinstance(lease, dict)
                    and leases_mod.lease_kind(lease) == "spawn"
                    and leases_mod.lease_worker(lease) is not None
                    and not process_matches(lease.get("pid"), lease.get("identity"))):
                # A live runner outlived its dispatcher: hold, alert, no replacement.
                self._notify(
                    "orphan_runner",
                    f"AI Team: задача {task_id} выполняется живым runner, "
                    "но диспетчер-владелец мёртв. Автоматический перезапуск "
                    "приостановлен, чтобы не создать дубликат.",
                    min_interval=3600.0,
                )
            lock_busy = leases_mod.task_lock_busy(self.root, task_id)
            if state == "active" or lock_busy:
                reap = self._reap_hung_lease_holder(task_id)
                if reap is None or not reap.success:
                    if lock_busy and state != "active":
                        self._notify(
                            "lock_without_lease",
                            f"AI Team: задача {task_id} держится lock без живого lease "
                            f"(состояние: {state}); вмешательство требуется.",
                            min_interval=3600.0,
                        )
                    return "busy", item
            if leases_mod.task_lock_busy(self.root, task_id):
                return "busy", item
            if leases_mod.lease_state(self.root, task_id) == "active":
                return "busy", item
            with leases_mod.hold_task_lock(self.root, task_id) as acquired:
                if not acquired:
                    return "busy", item
                fresh = self.store.load(task_id)
                status = fresh.get("status")
                if status not in RUNNING_STATUSES:
                    return "changed", fresh
                if leases_mod.lease_state(self.root, task_id) == "active":
                    return "busy", fresh
                orchestrator = _orchestrator()
                stage = fresh.get("active_stage") or {
                    "planning": "plan", "executing": "execute",
                    "reviewing": "review",
                }.get(status, "unknown")
                fresh["status"] = "interrupted"
                fresh["interrupted_stage"] = stage
                # #146: an isolated task's recovery snapshot belongs to its
                # verified worktree, not to the project root.
                workspace_root = self.root
                if fresh.get("worktree") is not None or (
                    fresh.get("isolate") is True and stage != "plan"
                ):
                    resolve = getattr(orchestrator, "resolve_task_workspace")
                    try:
                        workspace_root, fresh = resolve(self.root, self.store, fresh)
                        # resolve_task_workspace reloads the task from the store
                        # and returns that copy: re-apply the orphan transition
                        # or the task would stay `executing` and never resume
                        # (#281). Do not clobber a terminal/foreign state.
                        if fresh.get("status") in RUNNING_STATUSES:
                            fresh["status"] = "interrupted"
                            fresh["interrupted_stage"] = stage
                        elif (fresh.get("status") != "interrupted"
                              or fresh.get("interrupted_stage") != stage):
                            self.store.save(fresh)
                            return "changed", fresh
                    except Exception as exc:  # noqa: BLE001 — never record a root snapshot for a broken binding
                        fresh["recovery_paths"] = []
                        fresh["recovery_hashes"] = {}
                        fresh["error"] = (
                            "Диспетчер обнаружил осиротевший этап, но не смог подтвердить "
                            f"worktree задачи ({exc}); автоматическое продолжение запрещено."
                        )
                        self.store.save(fresh)
                        return "ready", fresh
                paths = orchestrator.git_status_paths(workspace_root)
                fresh["recovery_paths"] = paths
                fresh["recovery_hashes"] = orchestrator.hash_dirty_paths(workspace_root, paths)
                fresh["error"] = (
                    "Диспетчер обнаружил осиротевший этап (worker-процесс завершился). "
                    "Перед продолжением проверяются Git-состояние и завершённость этапа.")
                self.store.save(fresh)
                return "ready", fresh
        except (TaskStoreError, SupervisionError, leases_mod.LeaseError):
            return "busy", item
        return "busy", item

    # -- execution ------------------------------------------------------------

    def _attach_child_lease(self) -> int | None:
        """Record the runner in the spawn lease right after Popen (parent side).

        The Dispatcher writes the spawn claim and keeps its token in the lease
        context; this parent-side attach records the child as the runner. The
        orchestrator itself is not modified (ownership: ARENA-2). If the attach
        fails (lease reclaimed/replaced), the child is terminated and the task
        is retried without recording a failure.
        """
        context = self._lease_context
        if not context or self._child is None or not self._child_starttime:
            return None
        attached = leases_mod.attach_runner_lease(
            self.root, context["task_id"], context["token"],
            pid=self._child.pid, identity=self._child_starttime,
            pgid=self._child_pgid,
        )
        if attached:
            return None
        print("Диспетчер: lease не подтвердила запуск runner; задача не выполнена.")
        self._terminate_child()
        return 75

    def _release_my_lease(self, task_id: str) -> None:
        """Release the lease this dispatcher currently holds for *task_id*."""
        current = leases_mod.read_lease(self.root, task_id)
        if current is None:
            return
        if current.get("pid") != os.getpid() or current.get("identity") != self._parent_identity:
            return
        try:
            leases_mod.release_lease(
                self.root, task_id,
                pid=os.getpid(), identity=self._parent_identity,
                acquired_at=current.get("acquired_at"),
                runner_pid=current.get("runner_pid"),
                runner_starttime=current.get("runner_starttime"),
            )
        except (leases_mod.LeaseError, SupervisionError):
            pass

    def _default_runner(self, args: list[str], timeout: float) -> int:
        env = dict(os.environ)
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(_TEAM_ROOT) + (os.pathsep + existing if existing else "")
        log_path = supervision_dir(self.root) / "dispatcher-child.log"
        log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            if log_path.is_file() and not log_path.is_symlink() and log_path.stat().st_size > 5 * 1024 * 1024:
                os.replace(log_path, log_path.with_suffix(".log.1"))
        except OSError:
            pass
        started = time.monotonic()
        with open(log_path, "ab") as stream:
            try:
                os.chmod(log_path, 0o600)
            except OSError:
                pass
            try:
                self._child = subprocess.Popen(
                    [sys.executable, str(ORCHESTRATOR_PATH), "--root",
                     str(self.root), *args],
                    cwd=str(self.root), env=env, stdin=subprocess.DEVNULL,
                    stdout=stream, stderr=subprocess.STDOUT, close_fds=True,
                )
            except OSError as exc:
                print(f"Не удалось запустить оркестратор: {type(exc).__name__}: {exc}")
                return 127
            self._child_starttime = process_reaper.starttime_of(self._child.pid)
            try:
                self._child_pgid = os.getpgid(self._child.pid)
            except OSError:
                self._child_pgid = None
            attach_code = self._attach_child_lease()
            if attach_code is not None:
                return attach_code
            while True:
                try:
                    code = self._child.wait(timeout=1.0)
                    self._child = None
                    return code
                except subprocess.TimeoutExpired:
                    if self._stop.is_set():
                        self._terminate_child()
                        return 130
                    if time.monotonic() - started > timeout:
                        self._terminate_child()
                        return 124
                    if self._lease_task is not None and self._child is not None:
                        try:
                            leases_mod.refresh_lease(
                                self.root, self._lease_task,
                                pid=os.getpid(), identity=self._parent_identity,
                                runner_pid=self._child.pid,
                                runner_starttime=self._child_starttime,
                            )
                        except Exception:  # noqa: BLE001
                            pass

    def _terminate_child(self) -> None:
        child = self._child
        if child is None:
            return
        if child.poll() is not None:
            self._child = None
            self._child_starttime = None
            return
        # #159/#180: reap the runner's whole tree, not just the direct child,
        # so grandchildren (codex/executors) cannot keep writing the worktree
        # after the dispatcher returns on timeout/stop.
        outcome = process_reaper.reap_tree(
            child.pid, expected_starttime=self._child_starttime,
        )
        if not outcome.success:
            # Never leave the direct child running even when the tree reap is
            # ambiguous, but do not claim the tree was reaped.
            try:
                child.terminate()
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                try:
                    child.kill()
                    child.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            except OSError:
                pass
        try:
            child.wait(timeout=1.0)
        except (OSError, subprocess.TimeoutExpired):
            pass
        self._child = None
        self._child_starttime = None

    def _execute(self, item: dict[str, Any], decision: Decision,
                 now: float) -> int | None:
        task_id = str(item["id"])
        stage = str(item.get("active_stage") or item.get("pause_stage")
                    or item.get("interrupted_stage") or "")
        lease: dict[str, Any] | None = None
        try:
            lease = leases_mod.acquire_lease(
                self.root, task_id, stage=stage,
                pid=os.getpid(), identity=self._parent_identity, owner="spawn",
            )
        except (leases_mod.LeaseError, SupervisionError):
            # A live foreign owner (or an ambiguous pre-lock runner) holds the
            # lease: never interrupt/reclaim it, just skip this scan.
            reap = self._reap_hung_lease_holder(task_id)
            if reap is None or not reap.success:
                return None
            try:
                lease = leases_mod.acquire_lease(
                    self.root, task_id, stage=stage,
                    pid=os.getpid(), identity=self._parent_identity, owner="spawn",
                )
            except (leases_mod.LeaseError, SupervisionError):
                return None
        self._lease_token = lease.get("spawn_token")
        self._lease_task = task_id
        self._lease_context = {
            "root": str(self.root),
            "task_id": task_id,
            "token": self._lease_token or "",
        }
        status_before = str(item.get("status"))
        try:
            try:
                code = self.runner(list(decision.args), float(self.child_timeout))
            except Exception as exc:  # noqa: BLE001 — a runner crash must not kill the loop
                print(f"Диспетчер: runner завершился ошибкой {type(exc).__name__}: {exc}")
                code = 1
        finally:
            self._lease_context = None
            self._lease_task = None
            self._release_my_lease(task_id)
        self._after_run(task_id, status_before, code, now)
        return code

    def _after_run(self, task_id: str, status_before: str, code: int | None,
                   now: float) -> None:
        try:
            fresh = self.store.load(task_id)
        except TaskStoreError:
            return
        status_after = str(fresh.get("status"))
        state = _load_dispatcher_state(self.root)
        if status_after != status_before:
            # Real progress: the pipeline moved the task forward.
            self._clear_failure(state, task_id)
        elif code == 2 and leases_mod.task_lock_busy(self.root, task_id):
            # The orchestrator could not acquire the task lock and exits 2; the
            # lock is still held by another live process -> contention, not a
            # task failure (#N-4b). A real error releases its own lock, so the
            # next attempt (lock free) records the failure normally.
            pass
        elif code == 75:
            # Explicit contention exit (if a runner ever returns it): no
            # failure/backoff; retry on the next scan.
            pass
        elif code != 130:
            # No progress (even with exit code 0): back off instead of looping.
            self._record_failure(state, task_id, now)
            failure = state.get("task_failures", {}).get(task_id) or {}
            if int(failure.get("count", 0)) >= 3:
                _save_dispatcher_state(self.root, state)
                self._flag_intervention(fresh, reason="repeat-failure")
                return
        _save_dispatcher_state(self.root, state)
        if status_after in TASK_ATTENTION_STATUSES:
            self._flag_intervention(fresh, reason=status_after)
        elif status_after in PAUSED_STATUSES:
            self._notify_pause_once(fresh)

    # -- one scan ---------------------------------------------------------------

    def step(self, now: float | None = None) -> dict[str, Any]:
        current = self._now() if now is None else now
        try:
            items = self.store.list()
        except TaskStoreError as exc:
            print(f"Диспетчер: хранилище задач недоступно ({exc}); повтор позже.")
            return {"action": "idle", "wait": self.interval, "reason": "store-unavailable"}
        if self.store.last_list_errors:
            print(f"Диспетчер: повреждённых записей задач: "
                  f"{len(self.store.last_list_errors)} (не изменяются).")
        self._cleanup_flags(items)

        actionable: list[dict[str, Any]] = []
        for item in items:
            status = item.get("status")
            if status in RUNNING_STATUSES:
                try:
                    state, item = self._handle_active_stage(item)
                except Exception as exc:  # noqa: BLE001 — one broken task must not starve the scan
                    print(f"Диспетчер: задача {item.get('id')} не прошла проверку "
                          f"активного этапа ({type(exc).__name__}); пропуск.")
                    continue
                if state == "busy":
                    continue
                if state == "changed" and item.get("status") not in (
                        RUNNING_STATUSES | PAUSED_STATUSES | CONTINUE_STATUSES
                        | TASK_ATTENTION_STATUSES):
                    continue
            actionable.append(item)

        min_wait: float | None = None
        state = _load_dispatcher_state(self.root)
        ordered = sorted(actionable,
                         key=lambda entry: str(entry.get("created_at", "")))
        for item in ordered:
            task_id = str(item["id"])
            backoff_wait = self._failure_backoff(state, task_id, current)
            if backoff_wait is not None:
                min_wait = backoff_wait if min_wait is None else min(min_wait, backoff_wait)
                continue
            try:
                decision = self.decide(item, current)
            except Exception as exc:  # noqa: BLE001 — isolate per-task failures
                print(f"Диспетчер: не удалось оценить задачу {task_id} "
                      f"({type(exc).__name__}); пропуск.")
                continue
            if decision.run:
                try:
                    code = self._execute(item, decision, current)
                except Exception as exc:  # noqa: BLE001 — a post-run bookkeeping error must not abort the scan
                    print(f"Диспетчер: ошибка после запуска задачи {task_id} "
                          f"({type(exc).__name__}); пропуск.")
                    continue
                if code is None:
                    continue  # lease busy; scan the remaining tasks
                return {"action": "ran", "task": task_id, "args": decision.args,
                        "code": code, "wait": 0.0, "reason": decision.reason}
            if decision.wait is not None:
                min_wait = decision.wait if min_wait is None else min(min_wait, decision.wait)

        wait = self.interval if min_wait is None else max(
            1.0, min(float(min_wait), self.interval))
        return {"action": "idle", "wait": wait,
                "reason": "нет задач" if min_wait is None else "ожидание доступа"}

    # -- run loop -----------------------------------------------------------------

    def run(self) -> int:
        self.acquire_instance_lock()
        try:
            try:
                signal.signal(signal.SIGTERM, self._on_signal)
                signal.signal(signal.SIGINT, self._on_signal)
            except ValueError:
                pass
            self._write_heartbeat()
            self._heartbeat_thread = threading.Thread(
                target=self._heartbeat_loop, name="ai-team-dispatcher-heartbeat",
                daemon=True)
            self._heartbeat_thread.start()
            # Release stale leases left by a previous crashed dispatcher.
            try:
                reclaimed = leases_mod.reclaim_stale_leases(self.root)
                for lease in reclaimed:
                    print(f"Диспетчер: освобождён устаревший lease задачи "
                          f"{lease.get('task_id')} (владелец {lease.get('pid')} мёртв).")
            except SupervisionError:
                pass
            print(f"Диспетчер AI Team запущен (PID {os.getpid()}).")
            while not self._stop.is_set():
                try:
                    result = self.step()
                except Exception as exc:  # noqa: BLE001 — the loop must survive
                    print(f"Диспетчер: ошибка шага {type(exc).__name__}: {exc}")
                    result = {"wait": min(self.interval, 60.0)}
                self._stop.wait(float(result.get("wait", self.interval)))
            return 0
        finally:
            self._heartbeat_stop.set()
            self.release_instance_lock()

    def _on_signal(self, signum: int, frame: Any) -> None:  # noqa: ARG002
        self._stop.set()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _accept_root_after_subcommand(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--root", default=argparse.SUPPRESS, help=argparse.SUPPRESS)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Автономный Dispatcher AI Team: продолжение задач без участия владельца")
    parser.add_argument("--root", help="Корень целевого проекта AI Team")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="запустить цикл диспетчера")
    _accept_root_after_subcommand(run)
    run.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_SECONDS)
    run.add_argument("--poll-seconds", type=int, default=DEFAULT_POLL_SECONDS)
    run.add_argument("--child-timeout", type=int, default=DEFAULT_CHILD_TIMEOUT)
    run.add_argument("--max-wait-hours", type=int, default=DEFAULT_MAX_WAIT_HOURS)
    run.set_defaults(func=_cmd_run)

    once = sub.add_parser("once", help="один шаг сканирования (диагностика/тесты)")
    _accept_root_after_subcommand(once)
    once.add_argument("--poll-seconds", type=int, default=DEFAULT_POLL_SECONDS)
    once.set_defaults(func=_cmd_once)

    status = sub.add_parser("status", help="статус диспетчера, leases и очереди")
    _accept_root_after_subcommand(status)
    status.set_defaults(func=_cmd_status)

    check = sub.add_parser("check", help="проверка Dispatcher без запуска задач")
    _accept_root_after_subcommand(check)
    check.set_defaults(func=_cmd_check)
    return parser


def _cmd_run(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    dispatcher = Dispatcher(
        root,
        interval=args.interval,
        poll_seconds=args.poll_seconds,
        child_timeout=args.child_timeout,
        max_wait_hours=args.max_wait_hours,
    )
    from ai_team.notify import Notifier
    dispatcher.notifier = Notifier(root)
    try:
        # Проверка конфигурации до запуска цикла (предупреждения не блокируют).
        try:
            from ai_team.config_health import format_preflight, preflight_report
            pre = preflight_report()
            if pre.get("verdict") != "ok":
                print("Предупреждения конфигурации Dispatcher:")
                for line in format_preflight(pre):
                    print(f"  {line}")
        except Exception:  # noqa: BLE001 — диагностика не должна мешать запуску
            pass
        return dispatcher.run()
    except DuplicateInstanceError as exc:
        print(str(exc), file=sys.stderr)
        return 3


def _cmd_once(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    dispatcher = Dispatcher(root, poll_seconds=args.poll_seconds)
    dispatcher.acquire_instance_lock()
    try:
        result = dispatcher.step()
    finally:
        dispatcher.release_instance_lock()
    print(result)
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    status = collect_autonomy_status(root)
    record = status.get("components", {}).get("dispatcher", {})
    print("⚙️ Dispatcher")
    print(f"  статус: {record.get('status', 'never_started')}, "
          f"жив: {'да' if record.get('alive') else 'нет'}")
    if record.get("heartbeat_age_seconds") is not None:
        print(f"  heartbeat: {record['heartbeat_age_seconds']} с назад")
    print(f"  перезапусков: {record.get('restart_count', 0)}")
    if record.get("last_exit_reason"):
        print(f"  последнее падение: {record['last_exit_reason']}")
    if record.get("next_retry_at"):
        print(f"  следующая попытка: {record['next_retry_at']}")
    leases = leases_mod.scan_leases(root)
    print(f"  активных leases: {len(leases)}")
    for lease in leases[:10]:
        alive = leases_mod.lease_owner_alive(lease)
        print(f"    задача {lease.get('task_id')}: pid {lease.get('pid')} "
              f"({'жив' if alive else 'мёртв — устаревший'})")
    state = _load_dispatcher_state(root)
    failures = state.get("task_failures", {})
    print(f"  задач с backoff после ошибок: {len(failures)}")
    tasks = status.get("tasks", {})
    print(f"  очередь: {tasks.get('queue', 0)}, выполняется: {tasks.get('running', 0)}, "
          f"пауза: {tasks.get('paused', 0)}, вмешательство: {tasks.get('attention', 0)}")
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    checks: list[tuple[str, bool, str]] = []

    checks.append(("Модуль ai_team/dispatcher.py", Path(__file__).is_file(), __file__))
    checks.append(("Оркестратор", ORCHESTRATOR_PATH.is_file(), str(ORCHESTRATOR_PATH)))
    try:
        directory = supervision_dir(root)
        checks.append(("Каталог состояния", directory.is_dir(), str(directory)))
    except SupervisionError as exc:
        checks.append(("Каталог состояния", False, str(exc)))
    try:
        store = TaskStore(root)
        store.list()
        checks.append(("TaskStore", True, f"ошибок чтения: {len(store.last_list_errors)}"))
    except Exception as exc:  # noqa: BLE001
        checks.append(("TaskStore", False, type(exc).__name__))
    stream = try_lock(supervision_dir(root) / DISPATCHER_LOCK)
    lock_free = stream is not None
    release_lock(stream)
    checks.append(("Single-instance lock", True,
                   "свободен" if lock_free else "удерживается работающим Dispatcher"))
    try:
        state = _load_dispatcher_state(root)
        checks.append(("Состояние диспетчера", True,
                       f"intervention={len(state['intervention_notified'])}, "
                       f"failures={len(state['task_failures'])}"))
    except Exception as exc:  # noqa: BLE001
        checks.append(("Состояние диспетчера", False, type(exc).__name__))
    try:
        reclaimed_probe = leases_mod.scan_leases(root)
        checks.append(("Leases", True, f"всего: {len(reclaimed_probe)}"))
    except Exception as exc:  # noqa: BLE001
        checks.append(("Leases", False, type(exc).__name__))
    record = collect_autonomy_status(root).get("components", {}).get("dispatcher", {})
    age = record.get("heartbeat_age_seconds")
    dispatcher_alive = bool(record.get("alive", False))
    # Когда Supervisor остановлен по запросу, отсутствие heartbeat Dispatcher —
    # ожидаемое состояние (как в `supervisor doctor`), а не дефект проверки:
    # иначе `check-dispatcher` ложно падал на корректно остановленном стеке.
    try:
        desired = SupervisorStateStore(root).load().get("desired")
    except Exception:  # noqa: BLE001 — поведение по умолчанию: running
        desired = None
    if dispatcher_alive or desired != "stopped":
        checks.append(("Heartbeat диспетчера", dispatcher_alive,
                       "нет данных" if age is None else f"{age} с назад"))
    else:
        checks.append(("Heartbeat диспетчера", True,
                       "остановлен по запросу (Supervisor desired=stopped)"))
    preflight_lines: list[str] = []
    try:
        from ai_team.config_health import format_preflight, preflight_report
        pre = preflight_report()
        ready_roles = sum(1 for h in pre.get("roles", {}).values() if h.get("ready"))
        checks.append(("Конфигурация Router/policy", pre.get("verdict") != "errors",
                       f"verdict={pre.get('verdict')}, ключей={len(pre.get('key_names') or [])}, "
                       f"ролей готово={ready_roles}/5"))
        preflight_lines = format_preflight(pre)
    except Exception as exc:  # noqa: BLE001
        checks.append(("Конфигурация Router/policy", False, type(exc).__name__))

    failed = 0
    for label, ok, detail in checks:
        print(f"[{'OK' if ok else 'ISSUE'}] {label}: {detail}")
        if not ok:
            failed += 1
    for line in preflight_lines:
        print(f"[INFO] {line}")
    print("\nСетевых проверок не выполнялось.")
    return 1 if failed else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.root:
        args.root = str(Path.cwd().resolve())
    try:
        return int(args.func(args))
    except DuplicateInstanceError as exc:
        print(str(exc), file=sys.stderr)
        return 3
    except (SupervisionError, TaskStoreError, OSError, ValueError) as exc:
        print(f"Ошибка Dispatcher: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
