#!/usr/bin/env python3
"""Opt-in Telegram smoke runner for a DEDICATED test bot + disposable project.

Implements the safety gate and runner for docs/TELEGRAM_SMOKE_TEST.md.

Safety contract:
- Without ``--run`` (default, and with ``--preflight``): offline only. Prints the
  owner checklist and evaluates local preflight gates; NEVER imports or calls
  Telegram API, never starts the controller and never opens sockets.
- With ``--run``: refuses (exit code 2) BEFORE loading any Telegram API class
  unless ALL of these hold:
  1. ``AI_TEAM_TELEGRAM_SMOKE`` equals exactly
     ``I_HAVE_A_DEDICATED_TEST_BOT_AND_DISPOSABLE_PROJECT``;
  2. ``XDG_CONFIG_HOME`` and ``XDG_STATE_HOME`` are explicitly set, point to
     existing non-symlink directories and are NOT the real user's default
     ``~/.config`` or ``~/.local/state`` (or HOME itself);
  3. ``--project-root`` (or ``AI_TEAM_PROJECT_ROOT``) points to a dedicated
     disposable Git repository (``git rev-parse --show-toplevel`` equals it)
     which is NOT the AI TEAM installation checkout itself;
  4. The Telegram bot config in ``XDG_CONFIG_HOME/ai-team/telegram-controller.json``
     passes ``telegram_controller.load_config()`` (regular non-symlink file,
     private mode 0600/0400, valid bot-token format, positive int owner ID).
     The token is never printed and is redacted from child-process diagnostics;
  5. Router policy loads via ``load_policy()`` (rejects legacy paid-route
     fields); absence of confirmed free routes is allowed — it tests the safe
     fail-closed refusal of ``/new`` (step 5).

Even after a successful live session this script NEVER declares ``INTEGRATION
TESTED`` or ``DEVICE VERIFIED``: those require the owner to confirm each manual
item from ``docs/TELEGRAM_SMOKE_TEST.md``. Never run it in CI or on a production bot.
"""
from __future__ import annotations

import argparse
import math
import os
import signal
import subprocess
import sys
from pathlib import Path

TEAM_ROOT = Path(__file__).resolve().parents[1]
ACK_ENV = "AI_TEAM_TELEGRAM_SMOKE"
ACK_VALUE = "I_HAVE_A_DEDICATED_TEST_BOT_AND_DISPOSABLE_PROJECT"

OWNER_CHECKLIST = (
    "1. /start — меню и список команд.",
    "2. /status, /dashboard, /supervisor — честные статусы (остановленное/неизвестное не показано как running).",
    "3. /tasks, /models, /routes, /quota, /doctor — read-only диагностика, без ключей/секретов в ответах.",
    "4. Callback'и навигации + повтор старого callback подтверждения — replay exec/apply/delete/cancel отклонён.",
    "5. /new и безобидный запрос на 1 строку README — при отсутствии подтверждённого free-маршрута fail-closed "
    "без запроса к провайдеру; если настроен тестовый free-маршрут — только план, НЕ запускать выполнение.",
    "6. /queue во время plan и после завершения/ошибки — очередь и уведомление владельца согласованы.",
    "7. Кратковременный обрыв сети → восстановление — ограниченный reconnect без повторной обработки/выполнения команд.",
    "8. Остановка и рестарт контроллера (Ctrl+C, затем снова --run) — восстановление offset/inbox, нет авто-replay "
    "неопределённых queued-действий, ровно один poller.",
    "9. Сообщение со второго (не owner) аккаунта в личку — нет ответов и действий; бота НЕ добавлять в группы.",
)


def _real_user_default_paths() -> set[Path]:
    home = Path.home().expanduser().resolve()
    defaults = {
        home,
        home / ".config",
        home / ".local",
        home / ".local" / "state",
        home / ".local" / "share",
        Path("/root"),
        Path("/root/.config"),
        Path("/root/.local/state"),
    }
    # Also consider real passwd home if HOME was overridden to something custom.
    try:
        import pwd
        pw_home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
        defaults.update({pw_home / ".config", pw_home / ".local/state", pw_home / ".local/share"})
    except Exception:  # noqa: BLE001
        pass
    return defaults


def evaluate_preflight(env: dict[str, str] | None = None, project_arg: str | None = None) -> list[tuple[str, bool, str]]:
    """Run all offline preflight gates; returns (label, ok, detail) triples.

    Never reads/prints bot_token values and never touches network.
    """
    environ = os.environ if env is None else env
    results: list[tuple[str, bool, str]] = []

    ack_ok = environ.get(ACK_ENV) == ACK_VALUE
    results.append((f"{ACK_ENV} (явное подтверждение)", ack_ok,
                    "подтверждено" if ack_ok else f"нужно точное значение {ACK_VALUE} (см. docs/TELEGRAM_SMOKE_TEST.md)"))

    forbidden_dirs = _real_user_default_paths()
    for name in ("XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        raw = environ.get(name, "").strip()
        if not raw:
            results.append((name, False, "не задан в окружении (production default запрещён)"))
            continue
        p = Path(raw).expanduser()
        try:
            rp = p.resolve()
        except OSError:
            results.append((name, False, f"путь не разрешается: {raw}"))
            continue
        if p.is_symlink():
            results.append((name, False, f"{rp} является symlink — небезопасно"))
        elif not rp.is_dir():
            results.append((name, False, f"каталог не существует: {rp}"))
        elif rp in forbidden_dirs:
            results.append((name, False, f"{rp} — штатный/production путь пользователя; нужен отдельный тестовый каталог"))
        else:
            results.append((name, True, f"изолированный путь {rp}"))

    proj_raw = project_arg if project_arg is not None else environ.get("AI_TEAM_PROJECT_ROOT", "")
    proj_raw = (proj_raw or "").strip()
    if not proj_raw:
        results.append(("Disposable Git project (--project-root)", False,
                        "не задан --project-root / AI_TEAM_PROJECT_ROOT"))
    else:
        p = Path(proj_raw).expanduser()
        try:
            rp = p.resolve()
        except OSError:
            results.append(("Disposable Git project (--project-root)", False, f"путь не разрешается: {proj_raw}"))
            rp = None
        if rp is not None:
            team_root = TEAM_ROOT.resolve()
            if rp == team_root:
                results.append(("Disposable Git project (--project-root)", False,
                                "это каталог самого AI TEAM — запрещён; нужен отдельный disposable репозиторий"))
            elif not rp.is_dir():
                results.append(("Disposable Git project (--project-root)", False, f"не каталог: {rp}"))
            else:
                try:
                    proc = subprocess.run(
                        ["git", "-C", str(rp), "rev-parse", "--show-toplevel"],
                        capture_output=True, text=True, timeout=10, env=dict(os.environ),
                    )
                    top = Path(proc.stdout.strip()).resolve() if proc.returncode == 0 and proc.stdout.strip() else None
                    if top == rp:
                        results.append(("Disposable Git project (--project-root)", True, f"Git-корень {rp} (проверьте глазами, что проект одноразовый)"))
                    else:
                        results.append(("Disposable Git project (--project-root)", False,
                                        f"{rp} не является корнем Git-репозитория (git rev-parse rc={proc.returncode})"))
                except (OSError, subprocess.SubprocessError) as exc:
                    results.append(("Disposable Git project (--project-root)", False, f"git недоступен: {type(exc).__name__}"))

    # Load config + policy through project modules with temporary env overrides.
    prev_cfg = os.environ.get("XDG_CONFIG_HOME")
    prev_st = os.environ.get("XDG_STATE_HOME")
    try:
        if environ.get("XDG_CONFIG_HOME"):
            os.environ["XDG_CONFIG_HOME"] = environ["XDG_CONFIG_HOME"]
        else:
            os.environ.pop("XDG_CONFIG_HOME", None)
        if environ.get("XDG_STATE_HOME"):
            os.environ["XDG_STATE_HOME"] = environ["XDG_STATE_HOME"]
        else:
            os.environ.pop("XDG_STATE_HOME", None)

        sys.path.insert(0, str(TEAM_ROOT))
        cfg_isolated = any(label == "XDG_CONFIG_HOME" and ok for label, ok, _ in results)
        try:
            from ai_team.telegram_controller import config_path, load_config  # local file read only
            if not cfg_isolated:
                results.append(("Telegram config (0600, без symlink, валидная схема)", False,
                                "проверка пропущена: сначала задайте изолированный XDG_CONFIG_HOME (не ~/.config)"))
            else:
                try:
                    _token, owner_id = load_config(config_path())
                    results.append(("Telegram config (0600, без symlink, валидная схема)", True,
                                    f"конфиг {config_path()} принят load_config(); owner задан (id оканчивается на {str(owner_id)[-2:]})"))
                except Exception as exc:  # noqa: BLE001
                    results.append(("Telegram config (0600, без symlink, валидная схема)", False,
                                    f"{type(exc).__name__}: {exc}"))
        finally:
            if str(TEAM_ROOT) in sys.path:
                sys.path.remove(str(TEAM_ROOT))
    finally:
        if prev_cfg is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = prev_cfg
        if prev_st is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = prev_st

    try:
        sys.path.insert(0, str(TEAM_ROOT))
        from ai_team.router_policy import RouterPolicyError, load_policy
        prev_cfg = os.environ.get("XDG_CONFIG_HOME")
        try:
            if environ.get("XDG_CONFIG_HOME"):
                os.environ["XDG_CONFIG_HOME"] = environ["XDG_CONFIG_HOME"]
            policy = load_policy()
            free_counts = {
                role: len(policy["router_free_routes"].get(role, []))
                for role in ("general", "planner", "coder", "reviewer", "tester")
            }
            detail = f"free-only policy прочитана; бесплатных маршрутов по ролям: {free_counts} (0 = ожидаемый fail-closed тест шага 5)"
            results.append(("Router free-only policy", True, detail))
        except RouterPolicyError as exc:
            results.append(("Router free-only policy", False, f"политика отклонена (например платные маршруты запрещены): {str(exc)[:160]}"))
        except Exception as exc:  # noqa: BLE001
            results.append(("Router free-only policy", False, f"ошибка проверки policy: {type(exc).__name__}"))
        finally:
            if prev_cfg is None:
                os.environ.pop("XDG_CONFIG_HOME", None)
            else:
                os.environ["XDG_CONFIG_HOME"] = prev_cfg
            if str(TEAM_ROOT) in sys.path:
                sys.path.remove(str(TEAM_ROOT))
    except Exception as exc:  # noqa: BLE001
        results.append(("Router free-only policy", False, f"не удалось загрузить router_policy: {type(exc).__name__}"))

    return results


def _print_results(results: list[tuple[str, bool, str]]) -> None:
    for label, ok, detail in results:
        mark = "OK" if ok else "ОТКАЗ"
        print(f"[{mark}] {label}: {detail}")


def _print_checklist() -> None:
    print("Чек-лист владельца (9 пунктов из docs/TELEGRAM_SMOKE_TEST.md):")
    for line in OWNER_CHECKLIST:
        print("  " + line)


def _redact_output(text: str, token: str) -> str:
    from ai_team.telegram_controller import _redact_secrets
    cleaned = _redact_secrets(text)
    if token:
        cleaned = cleaned.replace(token, "[секрет скрыт]")
    return cleaned


def run_live(duration_seconds: float, project_root: Path) -> int:
    """Start the controller subprocess for a bounded smoke window (gates pre-checked)."""
    cfg_env_backup = os.environ.get("XDG_CONFIG_HOME")
    os.environ["XDG_CONFIG_HOME"] = str(Path(os.environ["XDG_CONFIG_HOME"]).resolve())
    sys.path.insert(0, str(TEAM_ROOT))
    try:
        from ai_team.telegram_controller import load_config
        token, _owner = load_config()
    finally:
        if str(TEAM_ROOT) in sys.path:
            sys.path.remove(str(TEAM_ROOT))
        if cfg_env_backup is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = cfg_env_backup

    child_env = dict(os.environ)
    child_env["PYTHONPATH"] = str(TEAM_ROOT) + (os.pathsep + child_env["PYTHONPATH"] if child_env.get("PYTHONPATH") else "")
    child_env["AI_TEAM_PROJECT_ROOT"] = str(project_root)
    controller_py = TEAM_ROOT / "ai_team" / "telegram_controller.py"
    cmd = [sys.executable, str(controller_py), "--root", str(project_root)]

    print("=== OPT-IN TELEGRAM SMOKE (ручной прогон владельца на ТЕСТОВОМ боте) ===")
    print(f"Установка AI TEAM: {TEAM_ROOT}")
    print(f"Одноразовый проект (--root контроллера): {project_root}")
    print(f"Окно наблюдения: {int(duration_seconds)} сек. Контроллер получит SIGINT (как Ctrl+C).")
    print("Этот запуск НЕ выполняет /new сам и НЕ запускает выполнение кода.")
    _print_checklist()
    print("--- Запускаю контроллер... ---", flush=True)

    proc = subprocess.Popen(
        cmd, cwd=str(project_root), env=child_env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        start_new_session=False,
    )
    interrupted = False
    try:
        try:
            out, err = proc.communicate(timeout=duration_seconds)
            if proc.returncode != 0:
                print(f"Контроллер завершился досрочно с кодом {proc.returncode} (ожидалась работа в течение окна).", file=sys.stderr)
                safe = _redact_output((out or "")[-3000:] + "\n" + (err or "")[-3000:], token)
                print(safe, file=sys.stderr)
                print("Результат: НЕ пройден (процесс упал). Статусы INTEGRATION TESTED / DEVICE VERIFIED не присваиваются.")
                return 1
            else:
                print(f"Контроллер штатно завершился сам (код 0) до конца окна ({int(duration_seconds)}с).")
                return 0
        except subprocess.TimeoutExpired:
            pass
    except KeyboardInterrupt:
        interrupted = True

    # Graceful Ctrl+C (SIGINT) to our child only; never kill unknown processes.
    if proc.poll() is None:
        try:
            proc.send_signal(signal.SIGINT)
        except OSError:
            pass
        try:
            out, err = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                out, err = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, err = proc.communicate(timeout=5)
        safe = _redact_output((out or "")[-2000:] + ("\n" + (err or "")[-2000:] if err else ""), token).strip()
        if safe:
            print("Диагностика контроллера (секреты замаскированы):\n" + safe)

    reason = "по Ctrl+C владельца" if interrupted else "окно наблюдения завершено штатно"
    print(f"\nКонтроллер остановлен ({reason}). Это НЕ автоматическая отметка прохождения чек-листа.")
    print("Сравните фактические ответы тестового бота с 9 пунктами выше и запишите их в отчёт "
          "(как требует docs/TELEGRAM_SMOKE_TEST.md, раздел Evidence and cleanup).")
    print("Статусы: UNIT TESTED/CI VERIFIED — по офлайн-сьюту; INTEGRATION TESTED — только после вашей явной сверки пунктов 1–9; "
          "DEVICE VERIFIED — только при прогоне на реальном Android; сейчас DEVICE VERIFIED=нет.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--run", action="store_true",
                   help="Запустить живой opt-in smoke (требует точный AI_TEAM_TELEGRAM_SMOKE, изолированные XDG_* и тестовый бот)")
    p.add_argument("--preflight", action="store_true",
                   help="Только офлайн-проверка предусловий (0 сетевых обращений), без запуска контроллера")
    p.add_argument("--project-root", default=None,
                   help="Каталог отдельного disposable Git-проекта (не установка AI TEAM)")
    p.add_argument("--duration", type=float, default=600.0,
                   help="Окно работы контроллера в секундах для --run (10..1800, по умолчанию 600)")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    results = evaluate_preflight(os.environ, args.project_root)
    dur = args.duration
    dur_ok = isinstance(dur, (int, float)) and not isinstance(dur, bool) and math.isfinite(dur) and 10.0 <= dur <= 1800.0
    results.append(("--duration в пределах 10..1800 сек", dur_ok, f"{dur}" if dur_ok else "некорректная длительность окна"))

    if not args.run:
        print("AI Team — Opt-in Telegram smoke (ОФЛАЙН-режим по умолчанию; сеть и запуск контроллера НЕ выполняются).")
        print("Подробный чек-лист и ограничения: docs/TELEGRAM_SMOKE_TEST.md\n")
        _print_results(results)
        print()
        _print_checklist()
        if all(ok for _, ok, _ in results):
            print("\nПредусловия выполнены локально. Живой прогон не запущен: добавьте --run для ручного запуска на тестовом боте.")
            return 0
        print("\nПредусловия НЕ выполнены (причины выше). Это нормально для CI/песочницы: живой smoke остаётся выключенным.")
        return 1

    if not all(ok for _, ok, _ in results):
        print("ОТКАЗ в запуске живого Telegram smoke: не выполнены обязательные предусловия безопасности.", file=sys.stderr)
        _print_results(results)
        print("Сеть и Telegram API не вызывались. Следуйте docs/TELEGRAM_SMOKE_TEST.md.", file=sys.stderr)
        return 2

    proj = Path(args.project_root or os.environ["AI_TEAM_PROJECT_ROOT"]).expanduser().resolve()
    return run_live(float(dur), proj)


if __name__ == "__main__":
    raise SystemExit(main())
