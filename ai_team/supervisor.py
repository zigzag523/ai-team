#!/usr/bin/env python3
"""Independent process Supervisor for AI Team AUTONOMY 3.0.

The Supervisor is deliberately independent from the Dispatcher and the Telegram
controller: it only observes them through PID identity records, heartbeats and
persisted state, and it can always restart them from a clean slate.

Responsibilities:

- keep exactly one Supervisor instance (flock-based single-instance lock);
- supervise the Dispatcher and the Telegram control process;
- detect crashes (dead PID / PID reuse / non-zero exit), stale heartbeats and
  hung processes;
- restart crashed components with capped exponential backoff + jitter and a
  rolling restart budget (no infinite restart loops);
- persist restart counters, last crash reason and next retry time;
- distinguish graceful stops (desired=stopped, SIGTERM) from crashes;
- expose run/start/stop/restart/status/doctor/logs CLI commands.

Nothing in here may weaken the Router policy: this module never talks to
providers and never enables paid routes.
"""
from __future__ import annotations

import argparse
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Sequence

_TEAM_ROOT = Path(__file__).resolve().parents[1]
if str(_TEAM_ROOT) not in sys.path:
    sys.path.insert(0, str(_TEAM_ROOT))

from ai_team.supervision import (  # noqa: E402
    DEFAULT_HANG_THRESHOLD_SECONDS,
    DEFAULT_INTERVAL_SECONDS,
    DEFAULT_STALE_HEARTBEAT_SECONDS,
    BackoffPolicy,
    DuplicateInstanceError,
    RestartBudget,
    SupervisorStateStore,
    SupervisionError,
    backoff_policy_from_env,
    collect_autonomy_status,
    default_state,
    fresh_component,
    heartbeat_age,
    iso_from_ts,
    pid_identity,
    process_matches,
    release_lock,
    stale_heartbeat_age,
    supervision_dir,
    time_now,
    try_lock,
    ts_from_iso,
    utc_now_iso,
    write_heartbeat,
)

MANAGED_COMPONENTS = ("dispatcher", "telegram")
SUPERVISOR_LOG = "supervisor.log"
DEFAULT_TERMINATE_GRACE_SECONDS = 5.0


def component_command(root: Path, name: str) -> list[str]:
    if name == "dispatcher":
        # -P: never import a same-named `ai_team` package from the target
        # project's working directory (cwd shadows PYTHONPATH for `-m`).
        return [sys.executable, "-P", "-m", "ai_team.dispatcher", "--root", str(root), "run"]
    if name == "telegram":
        return [sys.executable, str(_TEAM_ROOT / "ai_team" / "telegram_controller.py"),
                "--root", str(root)]
    raise SupervisionError(f"Неизвестный компонент: {name}.")


def component_log_path(root: Path, name: str) -> Path:
    return supervision_dir(root) / f"{name}.log"


def supervisor_log_path(root: Path) -> Path:
    return supervision_dir(root) / SUPERVISOR_LOG


class Launcher:
    """Process-control interface; tests inject their own implementation."""

    def start(self, root: Path, name: str, log_path: Path) -> dict[str, Any]:
        raise NotImplementedError

    def terminate(self, pid: int, identity: str | None,
                  grace: float = DEFAULT_TERMINATE_GRACE_SECONDS) -> str:
        raise NotImplementedError

    def poll(self, name: str) -> int | None:
        return None

    def forget(self, name: str) -> None:
        return None


class DefaultLauncher(Launcher):
    """Real subprocess launcher with TERM→KILL escalation."""

    def __init__(self) -> None:
        self._handles: dict[str, subprocess.Popen[bytes]] = {}
        self._streams: dict[str, Any] = {}
        # Process groups started by this launcher (start_new_session=True). The
        # dispatcher runs the orchestrator as an untracked child in the same
        # group, so signalling only the leader PID would leave the orchestrator
        # alive holding the task lock (#147). Groups stay registered until
        # teardown or until the group is fully reaped.
        self._groups: dict[int, int] = {}

    def start(self, root: Path, name: str, log_path: Path) -> dict[str, Any]:
        env = dict(os.environ)
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(_TEAM_ROOT) + (os.pathsep + existing if existing else "")
        log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        stream = open(log_path, "ab")
        try:
            process = subprocess.Popen(
                component_command(root, name),
                cwd=str(root),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=stream,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
        except Exception:
            stream.close()
            raise
        self._handles[name] = process
        self._streams[name] = stream
        self._groups[process.pid] = os.getpgid(process.pid)
        return {"pid": process.pid, "identity": pid_identity(process.pid)}

    def poll(self, name: str) -> int | None:
        handle = self._handles.get(name)
        if handle is None:
            return None
        code = handle.poll()
        if code is None:
            return None
        group = self._groups.get(handle.pid)
        if group is None or not self._group_alive(group):
            # No live descendants: the group mapping has no further use.
            self._groups.pop(handle.pid, None)
        self.forget(name)
        return code

    @staticmethod
    def _group_alive(group: int) -> bool:
        """True while any live (non-zombie) process belongs to ``group``."""
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                stat_text = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            closing = stat_text.rfind(")")
            if closing < 0:
                continue
            fields = stat_text[closing + 2:].split()
            # After the comm field: state(3), ppid(4), pgrp(5) -> indices 0, 1, 2.
            if len(fields) >= 3 and fields[0] != "Z" and fields[2] == str(group):
                return True
        return False

    def _wait_group_exit(self, group: int, timeout: float,
                         handle: subprocess.Popen[bytes] | None) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < deadline:
            if handle is not None:
                # Reap the leader so a zombie cannot mask the group.
                handle.poll()
            if not self._group_alive(group):
                return True
            time.sleep(0.05)
        if handle is not None:
            handle.poll()
        return not self._group_alive(group)

    def _terminate_group(self, group: int, grace: float,
                         handle: subprocess.Popen[bytes] | None) -> str | None:
        """Signal the whole group with TERM→KILL escalation.

        Returns None when the group cannot be signalled, so the caller can fall
        back to the legacy single-PID path.
        """
        try:
            os.killpg(group, signal.SIGTERM)
        except ProcessLookupError:
            return "already-dead"
        except OSError:
            return None
        outcome = "terminated"
        if not self._wait_group_exit(group, grace, handle):
            try:
                os.killpg(group, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError:
                pass
            outcome = "killed"
            if not self._wait_group_exit(group, 2.0, handle):
                outcome = "stuck"
        return outcome

    def terminate(self, pid: int, identity: str | None,
                  grace: float = DEFAULT_TERMINATE_GRACE_SECONDS) -> str:
        name, handle = None, None
        for candidate, candidate_handle in self._handles.items():
            if candidate_handle.pid == pid:
                name, handle = candidate, candidate_handle
                break
        group = self._groups.get(pid)
        # Only reap a group this launcher started and that is still alive (or
        # whose leader still matches): never signal an unrelated process group
        # after PID reuse.
        owned_group = group is not None and (
            process_matches(pid, identity)
            or (handle is not None and handle.poll() is None)
        )
        outcome = self._terminate_group(group, grace, handle) if owned_group else None
        if outcome is None:
            outcome = "already-dead"
            if process_matches(pid, identity):
                try:
                    os.kill(pid, signal.SIGTERM)
                    outcome = "terminated"
                except OSError:
                    outcome = "already-dead"
                deadline = time.monotonic() + max(0.0, grace)
                while outcome != "already-dead" and time.monotonic() < deadline:
                    if not process_matches(pid, identity):
                        break
                    time.sleep(0.05)
                if process_matches(pid, identity):
                    try:
                        os.kill(pid, signal.SIGKILL)
                        outcome = "killed"
                    except OSError:
                        pass
                    kill_deadline = time.monotonic() + 2.0
                    while time.monotonic() < kill_deadline:
                        if not process_matches(pid, identity):
                            break
                        time.sleep(0.05)
                    if process_matches(pid, identity):
                        outcome = "stuck"
        # Reap our own child so no zombie keeps the PID "alive" for checks.
        if handle is not None:
            try:
                handle.wait(timeout=1.0)
            except (subprocess.TimeoutExpired, OSError):
                pass
            if name is not None:
                self.forget(name)
        if group is not None:
            self._groups.pop(pid, None)
        return outcome

    def reap_group_after_crash(self, pid: int, identity: str | None = None,
                               grace: float = DEFAULT_TERMINATE_GRACE_SECONDS) -> str | None:
        """Reap a recorded group whose leader already died (#158).

        Only a group started by this launcher is signalled. The dead-leader
        allowance is safe because a pgid is not reused while live members hold
        it; if the recorded leader PID was reused by a foreign process, the
        group is forgotten without any signal.
        """
        group = self._groups.get(pid)
        handle = None
        for candidate in self._handles.values():
            if candidate.pid == pid:
                handle = candidate
                break
        if group is None or group <= 1 or group == os.getpgrp():
            self._groups.pop(pid, None)
            return None
        from ai_team import process_reaper

        leader = process_reaper.read_stat(pid)
        if leader is not None and leader.state != "Z":
            # A live process owns this PID. Only signal its group when we can
            # positively prove it is still the launched leader. With no
            # recorded identity (or a mismatching starttime) we cannot rule out
            # PID reuse, so fail closed and never signal the (possibly
            # recycled) process group.
            if identity is None or leader.starttime != identity:
                self._groups.pop(pid, None)
                return "forbidden"
        outcome = self._terminate_group(group, grace, handle)
        self._groups.pop(pid, None)
        return outcome

    def forget(self, name: str) -> None:
        self._handles.pop(name, None)
        stream = self._streams.pop(name, None)
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


class Supervisor:
    """Supervises managed components; all mutations go through the state store."""

    def __init__(
        self,
        root: Path,
        launcher: Launcher | None = None,
        interval: float = DEFAULT_INTERVAL_SECONDS,
        hang_threshold: float = DEFAULT_HANG_THRESHOLD_SECONDS,
        backoff: BackoffPolicy | None = None,
        budget: RestartBudget | None = None,
        notifier: Any = None,
        rng: Any = None,
    ) -> None:
        self.root = root.expanduser().resolve()
        self.launcher = launcher if launcher is not None else DefaultLauncher()
        self.interval = max(0.5, float(interval))
        self.hang_threshold = max(5.0, float(hang_threshold))
        self.backoff = backoff if backoff is not None else backoff_policy_from_env()
        self.budget = budget if budget is not None else RestartBudget()
        self.notifier = notifier
        self.rng = rng
        self.store = SupervisorStateStore(self.root)
        self._stop = threading.Event()
        self._stopping = False
        self._lock_stream: Any = None

    # -- instance lock -----------------------------------------------------

    def acquire_instance_lock(self) -> None:
        stream = try_lock(supervision_dir(self.root) / "supervisor.lock")
        if stream is None:
            raise DuplicateInstanceError("Supervisor уже запущен; второй экземпляр не создан.")
        self._lock_stream = stream

    def release_instance_lock(self) -> None:
        release_lock(self._lock_stream)
        self._lock_stream = None

    # -- notifications -----------------------------------------------------

    def _notify(self, event: str, text: str) -> None:
        if self.notifier is None:
            return
        try:
            # Dedup lives inside the production Notifier: a restart loop must
            # never spam Telegram, and delivery failures must never break
            # supervision.
            self.notifier.send(event, text)
        except Exception:  # noqa: BLE001 — notifications must never break supervision
            pass

    # -- one supervision tick ---------------------------------------------

    def tick(self, now: float | None = None) -> list[dict[str, Any]]:
        current = time_now() if now is None else now
        events: list[dict[str, Any]] = []
        with self.store.update() as state:
            desired = state.get("desired", "running")
            for name in MANAGED_COMPONENTS:
                record = state["components"].get(name)
                if not isinstance(record, dict):
                    record = fresh_component()
                    state["components"][name] = record
                if desired != "running":
                    self._ensure_stopped(record, name, current, events)
                else:
                    self._supervise(record, name, current, events)
        return events

    def _supervise(self, record: dict[str, Any], name: str, now: float,
                   events: list[dict[str, Any]]) -> None:
        status = str(record.get("status", "never_started"))

        # 1) A live child process that exited on its own (crash vs stop).
        exit_code = self.launcher.poll(name)
        if exit_code is not None:
            if self._stopping:
                self._mark_graceful(record, name, now, events,
                                    reason="supervisor останавливается")
            else:
                if exit_code == 0:
                    reason = "неожиданное завершение с кодом 0"
                elif exit_code < 0:
                    reason = f"процесс убит сигналом {-exit_code}"
                else:
                    reason = f"процесс завершился с кодом {exit_code}"
                # Reap the recorded group before forgetting the launcher: the
                # orchestrator/descendants may still hold the task lock (#158).
                self._reap_crashed_group(record)
                self.launcher.forget(name)
                self._record_crash(record, name, reason, now, events)
            return

        # 2) Evaluate a record that claims to be running.
        if status == "running":
            pid, identity = record.get("pid"), record.get("identity")
            if not process_matches(pid, identity):
                alive_wrong_identity = False
                try:
                    alive_wrong_identity = bool(pid) and not process_matches(pid, identity) \
                        and _pid_exists(pid)
                except Exception:  # noqa: BLE001
                    alive_wrong_identity = False
                reason = ("PID повторно использован другой системой"
                          if alive_wrong_identity else "процесс завершился")
                self._reap_crashed_group(record)
                self.launcher.forget(name)
                self._record_crash(record, name, reason, now, events)
                return
            age = heartbeat_age(self.root, name, now)
            if age is None:
                started = ts_from_iso(record.get("started_at"))
                if started is None or now - started > self.hang_threshold:
                    self._handle_hung(record, name, None, now, events)
                    return
            elif age > self.hang_threshold:
                self._handle_hung(record, name, age, now, events)
                return
            return  # healthy

        # 2b) Optional Telegram controller: without its config file the child
        # can only exit 2 in a loop ("Не найден файл настроек
        # telegram-controller.json").  That is a configuration state, not a
        # crash: record `not_configured` (no restart budget, no alerts) and
        # start the controller automatically once the config file appears.
        if name == "telegram":
            hint = _telegram_config_missing_hint()
            if hint:
                if status != "not_configured":
                    record["status"] = "not_configured"
                    record["pid"] = None
                    record["identity"] = None
                    record["next_retry_at"] = None
                    record["last_error"] = hint
                    events.append({"event": "not_configured", "component": name})
                return

        # 3) Terminal-ish states: honour backoff, budget, then (re)start.
        if status in {"crashed", "backoff", "hung", "waiting_budget",
                      "intervention_required", "stopped", "graceful",
                      "stuck", "never_started", "not_configured"}:
            next_retry = ts_from_iso(record.get("next_retry_at"))
            if next_retry is not None and now < next_retry:
                return
            allowed, frees_at = self.budget.allow(list(record.get("restart_times") or []), now)
            if not allowed and status != "never_started":
                first_entry = status != "waiting_budget"
                record["status"] = "waiting_budget"
                record["next_retry_at"] = iso_from_ts(frees_at)
                if first_entry:
                    count = int(record.get("restart_count", 0) or 0)
                    self._notify(
                        "retry_budget_exhausted",
                        f"AI Team: лимит перезапусков {name} исчерпан "
                        f"({count} за {int(self.budget.window_seconds)} с). "
                        f"Следующая попытка после {record['next_retry_at']}. "
                        "Требуется проверка причины падений.",
                    )
                    events.append({"event": "retry_budget_exhausted", "component": name,
                                   "next_retry_at": record["next_retry_at"]})
                return
            self._launch(record, name, now, events)

    def _ensure_stopped(self, record: dict[str, Any], name: str, now: float,
                        events: list[dict[str, Any]]) -> None:
        status = str(record.get("status", "never_started"))
        if status in {"graceful", "never_started", "not_configured"}:
            return
        pid, identity = record.get("pid"), record.get("identity")
        alive = process_matches(pid, identity)
        if alive:
            outcome = self.launcher.terminate(pid, identity)
            self.launcher.forget(name)
            if process_matches(pid, identity):
                record["status"] = "stuck"
                record["last_error"] = "Не удалось остановить компонент; требуется вмешательство."
                events.append({"event": "stop_failed", "component": name})
                return
            record["status"] = "graceful"
            record["pid"] = None
            record["identity"] = None
            record["stopped_at"] = iso_from_ts(now)
            record["next_retry_at"] = None
            events.append({"event": "stopped", "component": name, "outcome": outcome})
            return
        if status == "running":
            # Died while a stop was requested: that is a clean stop, not a crash.
            self.launcher.forget(name)
            record["status"] = "graceful"
            record["pid"] = None
            record["identity"] = None
            record["stopped_at"] = iso_from_ts(now)
            record["next_retry_at"] = None
            record["last_exit_reason"] = "процесс уже был остановлен"
            events.append({"event": "stopped", "component": name, "outcome": "already-dead"})
        # Records already in crashed/backoff/waiting_budget keep their crash
        # diagnostics: stopping the system must not erase the crash history.

    def _mark_graceful(self, record: dict[str, Any], name: str, now: float,
                       events: list[dict[str, Any]], reason: str) -> None:
        record["status"] = "graceful"
        record["pid"] = None
        record["identity"] = None
        record["stopped_at"] = iso_from_ts(now)
        record["next_retry_at"] = None
        record["last_exit_reason"] = reason
        events.append({"event": "graceful_exit", "component": name, "reason": reason})

    def _reap_crashed_group(self, record: dict[str, Any]) -> None:
        """Reap the recorded process group of a crashed leader (#158)."""
        reaper = getattr(self.launcher, "reap_group_after_crash", None)
        if reaper is None:
            return
        pid = record.get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
            return
        try:
            reaper(pid, record.get("identity"))
        except Exception:  # noqa: BLE001 — reaping must not break crash recording
            pass

    def _record_crash(self, record: dict[str, Any], name: str, reason: str,
                      now: float, events: list[dict[str, Any]]) -> None:
        record["restart_count"] = int(record.get("restart_count", 0) or 0) + 1
        record["last_exit_reason"] = str(reason)[:300]
        # Preserve the child's own last log line (redacted) so `status` can say
        # WHY the component died instead of only reporting the exit code.
        record["last_error"] = _component_crash_hint(self.root, name)
        record["last_exit_at"] = iso_from_ts(now)
        record["status"] = "crashed"
        record["pid"] = None
        record["identity"] = None
        recent = self.budget.recent(list(record.get("restart_times") or []), now)
        attempt = len(recent) + 1
        delay = self.backoff.delay(attempt, self.rng)
        record["next_retry_at"] = iso_from_ts(now + delay)
        count = int(record["restart_count"])
        self._notify(
            "component_crashed",
            f"AI Team: {name} аварийно завершён ({reason}). "
            f"Перезапуск №{count}, следующая попытка через {int(delay)} с "
            f"({record['next_retry_at']}).",
        )
        events.append({"event": "crashed", "component": name, "reason": reason,
                       "restart_count": count, "next_retry_at": record["next_retry_at"]})

    def _handle_hung(self, record: dict[str, Any], name: str, age: float | None,
                     now: float, events: list[dict[str, Any]]) -> None:
        detail = (f"heartbeat устарел на {age:.0f} с" if age is not None
                  else "heartbeat отсутствует")
        reason = f"зависший процесс: {detail}"
        pid, identity = record.get("pid"), record.get("identity")
        if process_matches(pid, identity):
            self.launcher.terminate(pid, identity)
        self.launcher.forget(name)
        self._record_crash(record, name, reason, now, events)
        events.append({"event": "hung_handled", "component": name})

    def _launch(self, record: dict[str, Any], name: str, now: float,
                events: list[dict[str, Any]]) -> None:
        # Never spawn a duplicate over a live process (crash-recovery race).
        if process_matches(record.get("pid"), record.get("identity")):
            record["status"] = "running"
            return
        log_path = component_log_path(self.root, name)
        try:
            started = self.launcher.start(self.root, name, log_path)
        except Exception as exc:  # noqa: BLE001
            # A failed spawn is still a restart attempt: without counting it
            # the backoff stays frozen at attempt #1 and the rolling budget
            # never trips, so a persistently unstartable component would be
            # retried forever in silence (the module promises "no infinite
            # restart loops").
            record["status"] = "crashed"
            record["restart_count"] = int(record.get("restart_count", 0) or 0) + 1
            record["last_error"] = f"Не удалось запустить {name}: {type(exc).__name__}: {exc}"[:300]
            recent = self.budget.recent(list(record.get("restart_times") or []), now)
            record["restart_times"] = recent + [now]
            delay = self.backoff.delay(len(recent) + 1, self.rng)
            record["next_retry_at"] = iso_from_ts(now + delay)
            count = int(record["restart_count"])
            self._notify(
                "component_start_failed",
                f"AI Team: не удалось запустить {name} "
                f"({type(exc).__name__}). Попытка №{count}, следующая через "
                f"{int(delay)} с ({record['next_retry_at']}). "
                "Требуется проверка причины.",
            )
            events.append({"event": "start_failed", "component": name,
                           "error": record["last_error"],
                           "restart_count": count,
                           "next_retry_at": record["next_retry_at"]})
            return
        pid = int(started["pid"])
        record.update({
            "status": "running",
            "pid": pid,
            "identity": started.get("identity"),
            "started_at": iso_from_ts(now),
            "last_start_at": iso_from_ts(now),
            "heartbeat_at": iso_from_ts(now),
            "next_retry_at": None,
            "last_error": "",
            "stopped_at": None,
        })
        if int(record.get("restart_count", 0) or 0) > 0:
            recent = self.budget.recent(list(record.get("restart_times") or []), now)
            record["restart_times"] = recent + [now]
            self._notify(
                "component_recovered",
                f"AI Team: {name} успешно перезапущен после аварии "
                f"(всего перезапусков: {record['restart_count']}).",
            )
        try:
            write_heartbeat(self.root, name, pid)
        except SupervisionError:
            pass
        events.append({"event": "started", "component": name, "pid": pid})

    # -- run loop ----------------------------------------------------------

    def request_stop(self) -> None:
        self._stop.set()

    def run(self) -> int:
        self.acquire_instance_lock()
        try:
            # Единый discovery ключей: поднять сохранённые .env до запуска
            # компонентов, чтобы дети унаследовали окружение.
            try:
                from ai_team.config_health import load_local_env
                load_local_env()
            except Exception:  # noqa: BLE001
                pass
            try:
                signal.signal(signal.SIGTERM, self._on_signal)
                signal.signal(signal.SIGINT, self._on_signal)
            except ValueError:
                # Not on the main thread (tests embed run() differently).
                pass
            with self.store.update() as state:
                supervisor_record = state.setdefault("supervisor", default_state()["supervisor"])
                supervisor_record.update({
                    "pid": os.getpid(),
                    "identity": pid_identity(os.getpid()),
                    "started_at": utc_now_iso(),
                    "stopped_at": None,
                    "instance_starts": int(supervisor_record.get("instance_starts", 0) or 0) + 1,
                })
            while not self._stop.is_set():
                try:
                    self.tick()
                except SupervisionError as exc:
                    print(f"Supervisor tick error: {exc}", file=sys.stderr)
                self._stop.wait(self.interval)
            self._stopping = True
            self.shutdown()
            return 0
        finally:
            self.release_instance_lock()

    def _on_signal(self, signum: int, frame: Any) -> None:  # noqa: ARG002
        self._stop.set()

    def shutdown(self) -> None:
        """Graceful shutdown: stop children, persist state, never corrupt tasks."""
        now = time_now()
        events: list[dict[str, Any]] = []
        with self.store.update() as state:
            for name in MANAGED_COMPONENTS:
                record = state["components"].get(name)
                if isinstance(record, dict):
                    self._ensure_stopped(record, name, now, events)
            supervisor_record = state.setdefault("supervisor", default_state()["supervisor"])
            supervisor_record["stopped_at"] = iso_from_ts(now)
            supervisor_record["pid"] = None
            supervisor_record["identity"] = None


def _telegram_config_missing_hint() -> str:
    """Actionable hint when the optional Telegram controller is unconfigured.

    Returns "" once ``telegram-controller.json`` exists, so the Supervisor can
    start the controller automatically after the owner runs
    ``scripts/configure_telegram.py``.
    """
    try:
        from ai_team.telegram_controller import config_path
        path = config_path()
    except Exception:  # noqa: BLE001 — never break supervision on import errors
        return ""
    try:
        if path.is_file() and not path.is_symlink():
            return ""
    except OSError:
        return ""
    return (f"Telegram не настроен: нет файла {path}. "
            "Настройка: scripts/configure_telegram.py")


def _component_crash_hint(root: Path, name: str) -> str:
    """Last non-empty log line of a crashed component, redacted (≤300 chars).

    Before this helper a crash only recorded the exit code ("процесс завершился
    с кодом 2"); the actual reason printed by the child (for example
    "RuntimeError: Не найден файл настроек …/telegram-controller.json. Сначала
    запусти scripts/configure_telegram.py") stayed buried in the component log
    and `status` could not tell the owner what to fix.
    """
    path = component_log_path(root, name)
    if not path.is_file() or path.is_symlink():
        return ""
    try:
        size = path.stat().st_size
        with path.open("rb") as stream:
            stream.seek(max(0, size - 4096))
            tail = stream.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    for raw_line in reversed(tail.splitlines()):
        line = raw_line.strip()
        if not line:
            continue
        # Surgical redaction first (keep the useful part of the diagnostic);
        # fail closed to the generic marker if anything still looks secret.
        try:
            from ai_team import secret_scan
            # Collapse `token=...` / `api_key: ...` style assignments without spaces.
            line = re.sub(
                r"(?i)(?<![A-Za-z0-9])((?:[A-Za-z0-9]+[_-])?(?:api[_-]?key|access[_-]?token|"
                r"refresh[_-]?token|secret|password|passwd|private[_-]?key|cookie|"
                r"auth[_-]?token|token))\s*[:=]\s*[^\s,;]+",
                r"\1=[скрыто]",
                line,
            )
            for pattern in secret_scan.SECRET_PATTERNS:
                line = pattern.sub("[секрет скрыт]", line)
            if secret_scan.contains_secret_like_text(line):
                line = "[секрет скрыт]"
        except Exception:  # noqa: BLE001 — redaction must never break crash recording
            line = "[секрет скрыт]"
        return line[:300]
    return ""


def _pid_exists(pid: Any) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Reporting helpers (CLI + Telegram)
# ---------------------------------------------------------------------------

def format_autonomy_report(status: dict[str, Any]) -> str:
    lines: list[str] = ["🛰 Автономия AI Team", ""]
    supervisor = status.get("supervisor", {})
    desired = status.get("desired", "running")
    if supervisor.get("alive"):
        lines.append(f"Supervisor: 🟢 работает (PID {supervisor.get('pid')})")
    else:
        lines.append("Supervisor: ⚪ не запущен"
                     + (" (желаемое состояние: остановлен)" if desired == "stopped" else ""))
    lines.append(f"Желаемое состояние: {'работа' if desired == 'running' else 'остановлен'}")
    components = status.get("components", {})
    if not components:
        lines.append("Компоненты: данные ещё не записаны")
    intervention_reasons: list[str] = []
    for name, record in components.items():
        label = "Диспетчер" if name == "dispatcher" else "Telegram" if name == "telegram" else name
        mark = "🟢" if record.get("alive") else "⚪"
        detail = record.get("status", "?")
        if record.get("alive"):
            age = record.get("heartbeat_age_seconds")
            detail += ", heartbeat " + ("нет данных" if age is None else f"{age:g} с назад")
        elif detail == "running":
            detail = "running, процесс не найден"
        elif detail == "not_configured":
            detail = "не настроен"
        lines.append(f"{label}: {mark} {detail}")
        if record.get("restart_count"):
            lines.append(f"  перезапусков: {record['restart_count']}")
        if record.get("last_exit_reason"):
            lines.append(f"  последнее падение: {record['last_exit_reason']}")
        if record.get("last_error"):
            lines.append(f"  причина: {record['last_error']}")
        if not record.get("alive") and record.get("status") not in {
                "graceful", "stopped", "never_started", "not_configured", None}:
            lines.append(f"  лог: scripts/ai-team-service logs {name}")
        if record.get("next_retry_at"):
            lines.append(f"  следующая попытка: {record['next_retry_at']}"
                         + (f" (через {record['next_retry_in_seconds']:g} с)"
                            if record.get("next_retry_in_seconds") is not None else ""))
        if record.get("needs_attention"):
            reason = f"{label}: {record.get('status', '?')}"
            if record.get("last_error"):
                reason += f" — {record['last_error'][:160]}"
            elif record.get("last_exit_reason"):
                reason += f" — {record['last_exit_reason']}"
            reason += f" (см. scripts/ai-team-service logs {name})"
            intervention_reasons.append(reason)
    tasks = status.get("tasks", {})
    lines.append("")
    lines.append(
        f"Задачи: в очереди {tasks.get('queue', 0)}, выполняется {tasks.get('running', 0)}, "
        f"на паузе {tasks.get('paused', 0)}, требуют вмешательства {tasks.get('attention', 0)}"
    )
    lines.append(f"Активных процессов: {status.get('active_processes', 0)}")
    if status.get("intervention_required"):
        if tasks.get("attention", 0):
            intervention_reasons.append(
                f"задач(и), требующих вмешательства: {tasks.get('attention', 0)} "
                "(scripts/ai-team-service dispatcher status)"
            )
        if intervention_reasons:
            lines.append("⚠️ Требуется вмешательство владельца:")
            lines.extend(f"  - {reason}" for reason in intervention_reasons)
        else:
            lines.append("⚠️ Требуется вмешательство владельца (подробности: scripts/ai-team-service doctor).")
    else:
        lines.append("Вмешательство не требуется.")

    # Provider status is strictly local metadata + recent error history.
    # Key presence/configuration is not proof that a model is reachable.
    try:
        from ai_team.router_diagnostics import provider_status_snapshot
        providers = provider_status_snapshot()
    except Exception:
        providers = []
    if providers:
        lines.extend(["", "Провайдеры Router (без сетевой проверки):"])
        labels = {
            "not_probed": "не проверялся",
            "endpoint_probe_ok": "последняя проверка endpoint успешна (модель не проверена)",
            "endpoint_probe_failed": "последняя проверка endpoint неуспешна",
            "failed_recently": "недавний отказ генерации",
            "disabled": "отключён",
            "adapter_missing": "адаптер отсутствует",
        }
        for item in providers[:12]:
            provider = str(item.get("provider") or "unknown")[:60]
            state_name = str(item.get("state") or "not_probed")
            detail = labels.get(state_name, "состояние неизвестно")
            checked_at = item.get("last_checked_at")
            if checked_at:
                detail += f"; последняя проверка {str(checked_at)[:19]}"
            model = item.get("last_error_model")
            category = item.get("last_error")
            if model:
                detail += f"; модель {str(model)[:90]}"
            if category:
                detail += f"; причина {str(category)[:60]}"
            lines.append(f"  • {provider}: {detail}")
        if len(providers) > 12:
            lines.append(f"  … ещё {len(providers) - 12} провайдер(ов)")
        lines.append(
            "Наличие API-ключа или запись в каталоге не означает, "
            "что модель реально доступна."
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _spawn_detached_supervisor(root: Path) -> None:
    log_path = supervisor_log_path(root)
    log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(_TEAM_ROOT) + (os.pathsep + existing if existing else "")
    stream = open(log_path, "ab")
    try:
        subprocess.Popen(
            [sys.executable, "-P", "-m", "ai_team.supervisor", "run", "--root", str(root)],
            cwd=str(root),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=stream,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    finally:
        stream.close()


def _supervisor_record(root: Path) -> dict[str, Any]:
    try:
        state = SupervisorStateStore(root).load()
    except SupervisionError:
        return {}
    record = state.get("supervisor")
    return dict(record) if isinstance(record, dict) else {}


def cmd_start(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    if not root.is_dir():
        print(
            f"Каталог целевого проекта не существует или недоступен: {root}\n"
            "Создай каталог или передай существующий путь через --project-root.",
            file=sys.stderr,
        )
        return 2
    # Проверка конфигурации ДО запуска: предупреждения печатаются, но не
    # блокируют старт (иначе невозможно продиагностировать сломанную среду).
    try:
        from ai_team.config_health import format_preflight, preflight_report
        pre = preflight_report()
        if pre.get("verdict") != "ok":
            print("Предупреждения конфигурации (старт не блокируется):")
            for line in format_preflight(pre):
                print(f"  {line}")
    except Exception:  # noqa: BLE001
        pass
    with SupervisorStateStore(root).update() as state:
        state["desired"] = "running"
    record = _supervisor_record(root)
    if process_matches(record.get("pid"), record.get("identity")):
        print(f"Supervisor уже работает (PID {record.get('pid')}).")
        return 0
    _spawn_detached_supervisor(root)
    deadline = time.monotonic() + max(1.0, float(getattr(args, "timeout", 8.0)))
    while time.monotonic() < deadline:
        record = _supervisor_record(root)
        if process_matches(record.get("pid"), record.get("identity")):
            print(f"Supervisor запущен (PID {record.get('pid')}).")
            return 0
        time.sleep(0.2)
    print("Supervisor не подтвердил запуск; проверь logs.", file=sys.stderr)
    _print_log_tail(supervisor_log_path(root), 20)
    return 1


def cmd_stop(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    with SupervisorStateStore(root).update() as state:
        state["desired"] = "stopped"
    record = _supervisor_record(root)
    timeout = max(1.0, float(getattr(args, "timeout", 12.0)))
    if process_matches(record.get("pid"), record.get("identity")):
        try:
            os.kill(int(record["pid"]), signal.SIGTERM)
        except OSError:
            pass
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not process_matches(record.get("pid"), record.get("identity")):
                break
            time.sleep(0.2)
        else:
            try:
                os.kill(int(record["pid"]), signal.SIGKILL)
            except OSError:
                pass
    # Belt and braces: stop orphaned components even if the supervisor died.
    state = SupervisorStateStore(root).load()
    now = time_now()
    for name, component in (state.get("components") or {}).items():
        if not isinstance(component, dict):
            continue
        pid, identity = component.get("pid"), component.get("identity")
        if process_matches(pid, identity):
            DefaultLauncher().terminate(pid, identity)
        if component.get("status") == "running":
            component["status"] = "graceful"
            component["pid"] = None
            component["identity"] = None
            component["stopped_at"] = iso_from_ts(now)
            component["next_retry_at"] = None
        # Crash diagnostics (crashed/waiting_budget records) are preserved.
    SupervisorStateStore(root).save(state)
    print("Остановлено: желаемое состояние = stopped, процессы завершены.")
    return 0


def cmd_restart(args: argparse.Namespace) -> int:
    code = cmd_stop(args)
    if code != 0:
        return code
    return cmd_start(args)


def _require_project_root(root: Path, command: str) -> bool:
    """Fail with a clear message instead of reporting a bogus unhealthy state."""
    if root.is_dir():
        return True
    print(
        f"Каталог целевого проекта не существует или недоступен: {root}\n"
        f"Проверь путь: запусти `{command} --project-root <существующий каталог>` "
        "или перейди в каталог проекта (AI_TEAM_PROJECT_ROOT).",
        file=sys.stderr,
    )
    return False


def cmd_status(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    if not _require_project_root(root, "scripts/ai-team-service status"):
        return 2
    status = collect_autonomy_status(root)
    print(format_autonomy_report(status))
    print(f"\nКаталог состояния: {status.get('state_directory')}")
    unhealthy = False
    if status.get("desired") == "running":
        supervisor_alive = status.get("supervisor", {}).get("alive")
        if not supervisor_alive:
            print("Supervisor не запущен — запусти: scripts/ai-team-service start")
        components = status.get("components", {})
        stale = {
            name: age
            for name, record in components.items()
            if (age := stale_heartbeat_age(record)) is not None
        }
        unhealthy = (not supervisor_alive) or any(
            not record.get("alive") and record.get("status") != "not_configured"
            for record in components.values()
        ) or bool(stale) or status.get("intervention_required", False)
        for name, age in stale.items():
            print(f"{name}: процесс жив, но heartbeat устарел на {age:.0f} с "
                  f"(порог {DEFAULT_STALE_HEARTBEAT_SECONDS:.0f} с) — "
                  f"компонент может зависнуть")
    if unhealthy and status.get("desired") == "running":
        print("Статус: НЕЗДОРОВЬЕ — часть системы не работает.")
        return 1
    print("Статус: здоров.")
    return 0


def _print_log_tail(path: Path, lines: int) -> None:
    if not path.exists() or path.is_symlink():
        print(f"(лог {path.name} отсутствует)")
        return
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        print(f"(не удалось прочитать лог: {exc})")
        return
    for line in content[-max(1, int(lines)):]:
        print(line)


def cmd_logs(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    if not _require_project_root(root, "scripts/ai-team-service logs"):
        return 2
    lines = int(getattr(args, "lines", 50) or 50)
    # Accept both `logs telegram` and `logs --component telegram`.
    component = getattr(args, "component", None) or getattr(args, "component_name", None)
    if component:
        if component not in MANAGED_COMPONENTS:
            print(f"Неизвестный компонент {component}; доступны: {', '.join(MANAGED_COMPONENTS)}",
                  file=sys.stderr)
            return 2
        _print_log_tail(component_log_path(root, component), lines)
        return 0
    _print_log_tail(supervisor_log_path(root), lines)
    for name in MANAGED_COMPONENTS:
        print(f"\n--- {name}.log ---")
        _print_log_tail(component_log_path(root, name), min(lines, 20))
    return 0


def _installed_termux_boot_hook(home: Path | None = None) -> Path | None:
    """Return a supported, regular Termux:Boot hook if one is installed."""
    boot_dir = (home or Path.home()) / ".termux" / "boot"
    for filename in ("50-ai-team.sh", "ai-team-service"):
        candidate = boot_dir / filename
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    return None

def cmd_doctor(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    if not _require_project_root(root, "scripts/ai-team-service doctor"):
        return 2
    checks: list[tuple[str, bool, str]] = []

    checks.append(("Python", sys.version_info >= (3, 11),
                   f"{sys.version_info.major}.{sys.version_info.minor}"))
    try:
        directory = supervision_dir(root)
        checks.append(("Каталог состояния Supervisor", directory.is_dir(), str(directory)))
    except SupervisionError as exc:
        checks.append(("Каталог состояния Supervisor", False, str(exc)))
        directory = None
    try:
        state = SupervisorStateStore(root).load()
        checks.append(("Файл состояния Supervisor", True,
                       f"desired={state.get('desired')}"))
    except SupervisionError as exc:
        state = default_state()
        checks.append(("Файл состояния Supervisor", False, str(exc)))

    if directory is not None:
        stream = try_lock(directory / "supervisor.lock")
        lock_free = stream is not None
        release_lock(stream)
        checks.append(("Single-instance lock Supervisor", True,
                       "свободен" if lock_free else "удерживается работающим экземпляром"))

    supervisor_record = state.get("supervisor") or {}
    supervisor_alive = process_matches(supervisor_record.get("pid"),
                                       supervisor_record.get("identity"))
    if state.get("desired") == "running":
        checks.append(("Supervisor работает", supervisor_alive,
                       f"PID {supervisor_record.get('pid')}" if supervisor_alive
                       else "не запущен (ai-team-service start)"))
    else:
        checks.append(("Supervisor остановлен по запросу", not supervisor_alive, "OK"))

    for name in MANAGED_COMPONENTS:
        record = state.get("components", {}).get(name) or {}
        status = record.get("status", "never_started")
        alive = process_matches(record.get("pid"), record.get("identity"))
        age = heartbeat_age(root, name)
        stale_age = stale_heartbeat_age(
            {"alive": alive, "heartbeat_age_seconds": age}
        )
        detail = (f"status={status}, alive={alive}, "
                  f"heartbeat={'нет' if age is None else f'{age:.0f} с назад'}, "
                  f"перезапусков={record.get('restart_count', 0)}")
        if record.get("last_exit_reason"):
            detail += f", падение: {record['last_exit_reason']}"
        if record.get("next_retry_at"):
            detail += f", следующая попытка: {record['next_retry_at']}"
        ok = alive if state.get("desired") == "running" else not alive
        if status == "never_started" and state.get("desired") != "running":
            ok = True
        if status == "not_configured":
            # Optional component: unconfigured is a documented state, not a fault.
            ok = True
            detail += f" ({record.get('last_error') or 'scripts/configure_telegram.py'})"
        if stale_age is not None:
            ok = False
            detail += f", heartbeat устарел на {stale_age:.0f} с"
        checks.append((f"Компонент {name}", ok, detail))

    module_names = ("supervision.py", "supervisor.py", "dispatcher.py", "notify.py")
    for module_name in module_names:
        path = _TEAM_ROOT / "ai_team" / module_name
        checks.append((f"Модуль ai_team/{module_name}", path.is_file(), str(path)))

    try:
        from ai_team.telegram_controller import config_path as telegram_config_path
        config = telegram_config_path()
        config_ok = config.is_file() and not config.is_symlink()
        checks.append(("Настройки Telegram", config_ok,
                       "найдены" if config_ok else f"нет {config} (scripts/configure_telegram.py)"))
    except Exception as exc:  # noqa: BLE001
        checks.append(("Настройки Telegram", False, type(exc).__name__))

    # Termux checks are informational: absence is only an issue on Termux.
    info_lines: list[str] = []
    termux = "com.termux" in os.environ.get("PREFIX", "")
    info_lines.append("Termux environment: "
                      + ("обнаружен" if termux else "не обнаружен (нормально вне Android)"))
    import shutil as _shutil
    wake_lock = _shutil.which("termux-wake-lock")
    if termux:
        checks.append(("termux-wake-lock", bool(wake_lock), wake_lock or "не найден"))
    else:
        info_lines.append("termux-wake-lock: не применим вне Termux")
    boot_script = _installed_termux_boot_hook()
    if termux:
        checks.append(("Termux:Boot скрипт", boot_script is not None,
                       str(boot_script) if boot_script is not None
                       else "не установлен (scripts/ai-team-service install-autostart)"))
    else:
        info_lines.append("Termux:Boot скрипт: не применим вне Termux")

    try:
        from ai_team.task_store import TaskStore
        store = TaskStore(root)
        items = store.list()
        corrupt = len(store.last_list_errors)
        checks.append(("TaskStore", corrupt == 0,
                       f"задач: {len(items)}, повреждённых: {corrupt}"))
    except Exception as exc:  # noqa: BLE001
        checks.append(("TaskStore", False, type(exc).__name__))

    try:
        from ai_team.config_health import format_preflight, preflight_report
        pre = preflight_report()
        ready_roles = sum(1 for h in pre.get("roles", {}).values() if h.get("ready"))
        checks.append(("Конфигурация Router/policy", pre.get("verdict") != "errors",
                       f"verdict={pre.get('verdict')}, "
                       f"ключей={len(pre.get('key_names') or [])}, "
                       f"ролей готово={ready_roles}/5"))
        info_lines.extend(format_preflight(pre))
    except Exception as exc:  # noqa: BLE001
        checks.append(("Конфигурация Router/policy", False, type(exc).__name__))

    failed = 0
    for label, ok, detail in checks:
        print(f"[{'OK' if ok else 'ISSUE'}] {label}: {detail}")
        if not ok:
            failed += 1
    for line in info_lines:
        print(f"[INFO] {line}")
    print("\nСетевых проверок и обращений к моделям не выполнялось.")
    return 1 if failed else 0


def cmd_check_supervisor(args: argparse.Namespace) -> int:
    """`check-supervisor` — та же офлайн-диагностика, что и `doctor`."""
    return cmd_doctor(args)


def cmd_check_dispatcher(args: argparse.Namespace) -> int:
    """`check-dispatcher` — офлайн-диагностика Dispatcher и leases."""
    # Локальный импорт: dispatcher не зависит от supervisor, но подтягивать
    # его на каждый запуск doctor не нужно.
    from ai_team.dispatcher import _cmd_check as dispatcher_check  # noqa: E402

    return dispatcher_check(args)


def _is_git_work_tree(path: Path) -> bool:
    """True if `path` is inside a Git work tree (used by `recover`).

    The orchestrator resolves the project with `git -C <root>`, so a non-Git
    target must be rejected here with a message naming the root, not the
    caller's working directory.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
            check=False, capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and bool(result.stdout.strip())


def cmd_recover(args: argparse.Namespace) -> int:
    """`recover` — отметить осиротевшие/прерванные задачи.

    Делегирует проверенной реализации оркестратора (`reconcile_task_workers`):
    логика восстановления не дублируется, файлы проекта не изменяются.
    Требует Git-рабочее дерево целевого проекта (иначе — понятная ошибка).
    """
    root = Path(args.root).expanduser().resolve()
    if not _require_project_root(root, "scripts/ai-team-service recover"):
        return 2
    if not _is_git_work_tree(root):
        print(
            f"recover требует Git-рабочее дерево: {root} не является Git-репозиторием "
            "(или git недоступен). Инициализируйте репозиторий или укажи существующий "
            "Git-каталог через --project-root.",
            file=sys.stderr,
        )
        return 2
    orchestrator = _TEAM_ROOT / ".codex" / "tools" / "ai_team_orchestrator.py"
    if not orchestrator.is_file():
        print(f"Оркестратор не найден: {orchestrator}", file=sys.stderr)
        return 2
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(_TEAM_ROOT) + (os.pathsep + existing if existing else "")
    result = subprocess.run(
        [sys.executable, str(orchestrator), "--root", str(root), "recover"],
        check=False, env=env,
    )
    return int(result.returncode)


def _accept_root_after_subcommand(parser: argparse.ArgumentParser) -> None:
    """Allow `supervisor status --root X` (and the service-manager's
    `--project-root X`, used by Termux:Boot scripts and the Telegram
    repo switcher) in addition to `--root X status`."""
    parser.add_argument("--root", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    parser.add_argument("--project-root", dest="root", default=argparse.SUPPRESS,
                        help=argparse.SUPPRESS)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Независимый Supervisor AI Team: контроль, перезапуск и диагностика процессов")
    parser.add_argument("--root", help="Корень целевого проекта AI Team")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="фоновый цикл супервизора (обычно через start)")
    _accept_root_after_subcommand(run)
    run.set_defaults(func=_cmd_run)

    for name, help_text in (
        ("start", "запустить Supervisor и его компоненты"),
        ("stop", "штатно остановить Supervisor и компоненты"),
        ("restart", "безопасный ручной перезапуск"),
    ):
        command = sub.add_parser(name, help=help_text)
        _accept_root_after_subcommand(command)
        command.add_argument("--timeout", type=float, default=12.0)
        command.set_defaults(func={"start": cmd_start, "stop": cmd_stop,
                                   "restart": cmd_restart}[name])

    status = sub.add_parser("status", help="статус автономной системы")
    _accept_root_after_subcommand(status)
    status.set_defaults(func=cmd_status)

    doctor = sub.add_parser("doctor", help="диагностика Supervisor/Dispatcher/восстановления")
    _accept_root_after_subcommand(doctor)
    doctor.set_defaults(func=cmd_doctor)

    check_supervisor = sub.add_parser(
        "check-supervisor", help="диагностика Supervisor (то же, что doctor)")
    _accept_root_after_subcommand(check_supervisor)
    check_supervisor.set_defaults(func=cmd_check_supervisor)

    check_dispatcher = sub.add_parser(
        "check-dispatcher", help="диагностика Dispatcher и leases (без запуска задач)")
    _accept_root_after_subcommand(check_dispatcher)
    check_dispatcher.set_defaults(func=cmd_check_dispatcher)

    recover = sub.add_parser(
        "recover", help="отметить осиротевшие/прерванные задачи (файлы проекта не меняются)")
    _accept_root_after_subcommand(recover)
    recover.set_defaults(func=cmd_recover)

    logs = sub.add_parser("logs", help="показать логи")
    _accept_root_after_subcommand(logs)
    logs.add_argument("--lines", type=int, default=50)
    logs.add_argument("--component", choices=MANAGED_COMPONENTS)
    logs.add_argument("component_name", nargs="?", choices=MANAGED_COMPONENTS,
                      help="имя компонента (альтернатива --component)")
    logs.set_defaults(func=cmd_logs)
    return parser


def _cmd_run(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve() if args.root else Path.cwd().resolve()
    supervisor = Supervisor(root)
    return supervisor.run()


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
    except SupervisionError as exc:
        print(f"Ошибка Supervisor: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
