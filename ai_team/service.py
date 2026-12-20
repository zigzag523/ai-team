#!/usr/bin/env python3
"""AI TEAM service manager: one entry point for the long-running processes.

Provides ``start|stop|restart|status|logs|doctor|install-autostart`` for the
Telegram controller and the watch-all dispatcher. Single-instance protection
is based on pid files with process start tokens (PID reuse safe) plus the
processes' own locks (telegram polling lock, dispatcher InstanceLease).

Stop is graceful and cooperative:
- Telegram controller exits between polls after consuming a stop flag file;
- dispatcher exits through its existing ``stop_requested`` control flag.
No SIGKILL is used by default; a process that outlives the timeout is
reported instead of being killed.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ai_team.runtime_monitor import RuntimeMonitor, _pid_alive, _process_start_token

APP = "ai-team"
STOP_WAIT_SECONDS = 45
LOG_ROTATE_BYTES = 5 * 1024 * 1024
COMPONENTS = ("telegram", "dispatcher")


def state_base() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")).expanduser()


def config_base() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")).expanduser()


def install_root() -> Path:
    return Path(__file__).resolve().parents[1]


def service_dir() -> Path:
    return state_base() / APP / "service"


def logs_dir() -> Path:
    return state_base() / APP / "logs"


def _ensure_private_state_dir(path: Path) -> None:
    app_dir = state_base() / APP
    if app_dir.is_symlink() or path.is_symlink():
        raise RuntimeError("Каталог состояния сервиса AI TEAM не должен быть symlink.")
    app_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(app_dir, 0o700)
    os.chmod(path, 0o700)


def pid_path(component: str) -> Path:
    return service_dir() / f"{component}.pid"


def telegram_stop_flag() -> Path:
    return state_base() / APP / "telegram-controller" / "stop_requested"


def service_env_path() -> Path:
    return config_base() / APP / "service.env"


def boot_script_path() -> Path:
    home_boot = Path(os.environ.get("HOME", str(Path.home()))).expanduser() / ".termux" / "boot"
    return home_boot / "ai-team-service"


def _read_json(path: Path) -> dict[str, Any]:
    if path.parent.is_symlink() or path.is_symlink():
        raise RuntimeError(f"Файл или каталог состояния {path.name} не должен быть symlink.")
    if not path.exists():
        return {}
    if not path.is_file() or path.stat().st_size > 64 * 1024:
        raise RuntimeError(f"Файл состояния {path.name} недоступен или слишком большой.")
    if os.name == "posix":
        if path.parent.stat().st_mode & 0o077 or path.stat().st_mode & 0o077:
            raise RuntimeError(f"Небезопасные права файла состояния {path.name}; требуются 700/600.")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        raise RuntimeError(f"Файл состояния {path.name} повреждён; запуск остановлен без перезаписи.") from None
    if not isinstance(data, dict):
        raise RuntimeError(f"Некорректная схема файла состояния {path.name}; запуск остановлен.")
    return data


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    if path.parent.is_symlink() or path.is_symlink():
        raise RuntimeError(f"Файл или каталог состояния {path.name} не должен быть symlink.")
    _ensure_private_state_dir(path.parent)
    fd, temp_name = _mkstemp(path.parent, f".{path.name}-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
        try:
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            # Some Android filesystems do not support directory fsync.
            pass
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _mkstemp(directory: Path, prefix: str) -> tuple[int, str]:
    import tempfile
    return tempfile.mkstemp(prefix=prefix, dir=str(directory))


def component_pid(component: str) -> int | None:
    if component not in COMPONENTS:
        raise ValueError(f"Неизвестный компонент сервиса: {component}")
    path = pid_path(component)
    if not path.exists() and not path.is_symlink():
        return None
    record = _read_json(path)
    pid = record.get("pid")
    token = record.get("start_token")
    if type(pid) is not int or pid <= 0 or record.get("component") != component:
        raise RuntimeError(f"Некорректная PID-запись {path.name}; запуск остановлен.")
    if token is not None and (not isinstance(token, str) or not token):
        raise RuntimeError(f"Некорректная start_token в {path.name}; запуск остановлен.")
    if not _pid_alive(pid):
        return None
    if token is None and _process_start_token(pid) is not None:
        raise RuntimeError(
            f"В живой PID-записи {path.name} отсутствует start_token; "
            "невозможно безопасно исключить переиспользование PID."
        )
    if _pid_alive(pid, token):
        return pid
    return None


def _component_command(component: str, project_root: Path) -> list[str]:
    root = install_root()
    if component == "telegram":
        return [sys.executable, str(root / "ai_team" / "telegram_controller.py"),
                "--root", str(project_root)]
    if component == "dispatcher":
        return [sys.executable, str(root / ".codex" / "tools" / "ai_team_orchestrator.py"),
                "--root", str(project_root), "watch-all"]
    raise ValueError(f"Неизвестный компонент сервиса: {component}")


def _rotate_log(path: Path) -> None:
    try:
        if path.is_file() and path.stat().st_size > LOG_ROTATE_BYTES:
            rotated = path.with_suffix(path.suffix + ".1")
            os.replace(path, rotated)
    except OSError:
        pass


def start(project_root: Path, components: tuple[str, ...] = COMPONENTS,
          spawn: Callable[..., Any] | None = None) -> int:
    # Resolved at call time so tests can patch subprocess.Popen.
    spawn = subprocess.Popen if spawn is None else spawn
    _ensure_private_state_dir(service_dir())
    _ensure_private_state_dir(logs_dir())
    rc = 0
    for component in components:
        running = component_pid(component)
        if running is not None:
            print(f"[OK] {component}: уже запущен (pid {running}).")
            continue
        if component == "telegram":
            # A stale stop flag from a previous run must not kill the new one.
            flag = telegram_stop_flag()
            if flag.exists() and not flag.is_symlink():
                flag.unlink()
        if component == "dispatcher":
            # Clear a stale stop request left while the dispatcher was down.
            monitor = RuntimeMonitor(_task_store_dir(project_root))
            monitor.update_control(stop_requested=False)
        log_path = logs_dir() / f"{component}.log"
        _rotate_log(log_path)
        command = _component_command(component, project_root)
        env = dict(os.environ)
        env["PYTHONPATH"] = str(install_root()) + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
        with open(log_path, "ab", buffering=0) as log_stream:
            process = spawn(
                command,
                cwd=str(project_root),
                stdin=subprocess.DEVNULL,
                stdout=log_stream,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=env,
            )
        record = {
            "pid": process.pid,
            "start_token": _process_start_token(process.pid),
            "component": component,
            "project_root": str(project_root),
            "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "log": str(log_path),
        }
        try:
            _write_json(pid_path(component), record)
        except (OSError, RuntimeError) as exc:
            # Never leave an untracked daemon behind if durable identity storage failed.
            try:
                process.terminate()
            except (OSError, ProcessLookupError):
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                print(f"[!!] {component}: не удалось подтвердить остановку после ошибки PID state; "
                      "автоматическое принудительное убийство не выполняется.", file=sys.stderr)
            except (OSError, ProcessLookupError):
                pass
            print(f"[!!] {component}: не удалось сохранить PID state ({type(exc).__name__}); "
                  "запуск отменён.", file=sys.stderr)
            rc = 1
            continue
        print(f"[OK] {component}: запущен (pid {process.pid}); лог {log_path}.")
    return rc


def _task_store_dir(project_root: Path) -> Path:
    from ai_team.task_store import TaskStore
    return TaskStore(project_root).directory


def stop(components: tuple[str, ...] = COMPONENTS, timeout: int = STOP_WAIT_SECONDS) -> int:
    requested: dict[str, int] = {}
    for component in components:
        pid = component_pid(component)
        if pid is None:
            print(f"[OK] {component}: не запущен.")
            continue
        requested[component] = pid
        if component == "telegram":
            flag = telegram_stop_flag()
            flag.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd, temp_name = _mkstemp(flag.parent, ".stop-")
            os.close(fd)
            os.replace(temp_name, flag)
            try:
                os.chmod(flag, 0o600)
            except OSError:
                pass
            print(f"[..] {component}: запрошена остановка (pid {pid}).")
        elif component == "dispatcher":
            # The dispatcher root is recorded in its pid file.
            record = _read_json(pid_path(component))
            root = Path(str(record.get("project_root") or os.getcwd()))
            monitor = RuntimeMonitor(_task_store_dir(root))
            monitor.update_control(stop_requested=True)
            print(f"[..] {component}: запрошена остановка (pid {pid}).")
    deadline = time.monotonic() + max(1, timeout)
    while requested and time.monotonic() < deadline:
        for component in list(requested):
            if component_pid(component) is None:
                requested.pop(component)
                print(f"[OK] {component}: остановлен.")
        if requested:
            time.sleep(0.5)
    failed = False
    for component, pid in requested.items():
        failed = True
        print(f"[!!] {component}: не остановился за {timeout} с (pid {pid}); "
              "автоубийство не выполняется. Проверь логи: ai-team service logs " + component)
    return 1 if failed else 0


def status(project_root: Path) -> int:
    print("=== AI TEAM service status ===")
    print(f"Проект: {project_root}")
    healthy = True
    for component in COMPONENTS:
        pid = component_pid(component)
        if pid is None:
            print(f"[..] {component}: остановлен")
            continue
        record = _read_json(pid_path(component))
        print(f"[OK] {component}: запущен (pid {pid}), "
              f"старт {str(record.get('started_at') or '?')[:19]}, лог {record.get('log', '?')}")
    flag = telegram_stop_flag()
    if flag.exists():
        print("[..] telegram: есть непогашенный флаг остановки")
    try:
        from ai_team.task_store import TaskStore
        tasks = TaskStore(project_root).list()
    except Exception as exc:  # noqa: BLE001
        healthy = False
        tasks = []
        print(f"[!!] задачи недоступны: {type(exc).__name__}")
    monitor = RuntimeMonitor(_task_store_dir(project_root))
    snapshot = monitor.snapshot(tasks)
    age = snapshot.get("heartbeat_age_seconds")
    age_text = "нет данных" if age is None else f"{int(age)} с назад"
    print(f"dispatcher: state={snapshot.get('state', '?')}, "
          f"workers={snapshot.get('workers', '?')}/{snapshot.get('configured_workers', '?')}, "
          f"heartbeat {age_text}, в очереди {snapshot.get('queued', 0)}")
    if tasks:
        active = [item for item in tasks if item.get("status") in {
            "created", "planning", "executing", "reviewing", "interrupted",
            "quota_paused", "router_paused",
        }]
        print(f"задачи: всего {len(tasks)}, активных/незавершённых {len(active)}")
    return 0 if healthy else 1


def logs(component: str, lines: int = 80) -> int:
    if component not in COMPONENTS:
        print(f"Неизвестный компонент: {component}. Доступны: {', '.join(COMPONENTS)}", file=sys.stderr)
        return 2
    path = logs_dir() / f"{component}.log"
    if not path.is_file():
        print(f"Лог {path} ещё не создан.")
        return 0
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        print(f"Не удалось прочитать лог: {exc}", file=sys.stderr)
        return 1
    for line in content[-max(1, min(lines, 2000)):]:
        print(line)
    return 0


def doctor(project_root: Path) -> int:
    print("=== AI TEAM service doctor ===")
    problems = 0

    def check(ok: bool, label: str, hint: str = "") -> None:
        nonlocal problems
        if ok:
            print(f"[OK] {label}")
        else:
            problems += 1
            print(f"[MISSING] {label}" + (f" — {hint}" if hint else ""))

    check(sys.version_info >= (3, 11), f"Python {sys.version.split()[0]} (нужен 3.11+)")
    for binary in ("git", "gh", "codex"):
        found = _which(binary)
        check(bool(found), f"{binary}: {found or 'не найден'}",
              "установи и авторизуй (для codex — codex login)" if binary in {"gh", "codex"} else "установи git")
    token_path = config_base() / APP / "telegram-controller.json"
    check(token_path.is_file() and not token_path.is_symlink(),
          "Telegram-конфиг", "настрой через scripts/configure_telegram.py")
    check(boot_script_path().is_file(), "Termux:Boot скрипт",
          "ai-team service install-autostart (и открой Termux:Boot один раз после установки)")
    for component in COMPONENTS:
        pid = component_pid(component)
        print(f"[{'OK' if pid else '..'}] {component}: "
              + (f"запущен (pid {pid})" if pid else "остановлен"))
    log_path = logs_dir() / "dispatcher.log"
    if log_path.is_file():
        try:
            check(log_path.stat().st_mode & 0o077 == 0, "права логов dispatcher (600)",
                  "chmod 600 " + str(log_path))
        except OSError:
            pass
    print(f"Логи: {logs_dir()}")
    print(f"Состояние: {service_dir()}")
    return 1 if problems else 0


def _which(binary: str) -> str | None:
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        candidate = Path(directory) / binary
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def install_autostart(project_root: Path, boot_dir: Path | None = None) -> int:
    target_dir = boot_dir or boot_script_path().parent
    target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    script_path = target_dir / "ai-team-service"
    root = install_root()
    # Persist the chosen project root for the boot script (no secrets).
    env_path = service_env_path()
    env_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temp_name = _mkstemp(env_path.parent, ".service-env-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(f'AI_TEAM_ROOT="{root}"\n')
            stream.write(f'AI_TEAM_PROJECT_ROOT="{project_root}"\n')
        os.replace(temp_name, env_path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    script = f"""#!/data/data/com.termux/files/usr/bin/sh
# AI TEAM autostart (Termux:Boot). ВАЖНО: открой приложение Termux:Boot
# один раз после установки, иначе этот скрипт не будет запускаться.
command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock || true
if [ -f "$HOME/.config/{APP}/service.env" ]; then
  . "$HOME/.config/{APP}/service.env"
fi
AI_TEAM_ROOT="${{AI_TEAM_ROOT:-{root}}}"
AI_TEAM_PROJECT_ROOT="${{AI_TEAM_PROJECT_ROOT:-{project_root}}}"
cd "$AI_TEAM_PROJECT_ROOT" || exit 1
sh "$AI_TEAM_ROOT/scripts/ai-team-service" start --project-root "$AI_TEAM_PROJECT_ROOT" >/dev/null 2>&1 || true
"""
    fd, temp_name = _mkstemp(target_dir, ".boot-")
    try:
        os.fchmod(fd, 0o700)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(script)
        os.replace(temp_name, script_path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    os.chmod(script_path, 0o700)
    print(f"[OK] Boot-скрипт: {script_path}")
    print(f"[OK] Переменные проекта: {env_path}")
    print("Напоминание: после установки открой приложение Termux:Boot один раз — "
          "без этого Android не запустит boot-скрипты.")
    print("Termux:Boot и termux-wake-lock не гарантируют абсолютный 24/7: "
          "настройки экономии батареи устройства могут останавливать фоновые процессы. "
          "Диагностика: ai-team service status / logs.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="AI TEAM service: Telegram + dispatcher lifecycle")
    parser.add_argument("--project-root", default=None,
                        help="корень целевого Git-проекта (по умолчанию $AI_TEAM_PROJECT_ROOT или $PWD)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("start", help="запустить telegram и dispatcher (без дублей)")
    sub.add_parser("stop", help="мягкая остановка обоих компонентов")
    sub.add_parser("restart", help="stop + start")
    sub.add_parser("status", help="состояние процессов, heartbeat и задач")
    logs_parser = sub.add_parser("logs", help="показать хвост лога")
    logs_parser.add_argument("component", choices=COMPONENTS)
    logs_parser.add_argument("--lines", type=int, default=80)
    sub.add_parser("doctor", help="проверка окружения и конфигурации")
    autostart = sub.add_parser("install-autostart",
                               help="создать Termux:Boot скрипт и service.env")
    autostart.add_argument("--boot-dir", default=None,
                           help="каталог boot-скриптов (по умолчанию ~/.termux/boot)")
    return parser


def _resolve_project_root(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_root = os.environ.get("AI_TEAM_PROJECT_ROOT")
    if env_root:
        return Path(env_root).expanduser().resolve()
    # Fall back to the active project of the registry (Telegram «📁 Репозитории»).
    try:
        from ai_team.project_registry import active_project
        record = active_project()
        if record and record.get("local_path"):
            return Path(record["local_path"]).expanduser().resolve()
    except Exception:  # noqa: BLE001
        pass
    return Path(os.getcwd()).resolve()


def _delegate_to_autonomy3(args: argparse.Namespace, project_root: Path) -> int | None:
    """Route legacy service CLI lifecycle to Supervisor when AUTONOMY 3.0 exists.

    Keeping ``install-autostart`` here preserves its compatibility/config writer,
    while preventing old direct ``watch-all`` startup alongside Supervisor.
    """
    import importlib
    try:
        # import_module honours sys.modules deterministically even when the
        # real ai_team.supervisor was already bound as a package attribute.
        supervisor_module = importlib.import_module("ai_team.supervisor")
    except ModuleNotFoundError as exc:
        if exc.name == "ai_team.supervisor":
            return None
        raise
    command = ["--root", str(project_root), args.cmd]
    if args.cmd in {"start", "stop", "restart"}:
        command.extend(["--timeout", str(STOP_WAIT_SECONDS)])
    elif args.cmd == "logs":
        command.extend(["--lines", str(args.lines)])
        if args.component:
            command.extend(["--component", args.component])
    return int(supervisor_module.main(command))


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    project_root = _resolve_project_root(args.project_root)
    if args.cmd != "install-autostart":
        delegated = _delegate_to_autonomy3(args, project_root)
        if delegated is not None:
            return delegated
    if args.cmd == "start":
        return start(project_root)
    if args.cmd == "stop":
        return stop()
    if args.cmd == "restart":
        code = stop()
        if code != 0:
            return code
        return start(project_root)
    if args.cmd == "status":
        return status(project_root)
    if args.cmd == "logs":
        return logs(args.component, args.lines)
    if args.cmd == "doctor":
        return doctor(project_root)
    if args.cmd == "install-autostart":
        boot_dir = Path(args.boot_dir).expanduser() if args.boot_dir else None
        return install_autostart(project_root, boot_dir)
    parser.error(f"Неизвестная команда: {args.cmd}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
