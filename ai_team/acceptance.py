"""AUTONOMOUS QUALITY ENGINE (Milestone 2.1, Part C): ``ai-team acceptance``.

Offline acceptance checks (1–16), optional ``--full`` (pytest + health) and
opt-in ``--live`` (free allow-list routes only, never paid, minimal requests),
plus a sanitized diagnostics report suitable for sending to GPT-2:

- ``acceptance-report.json`` + ``acceptance-report.txt``
- optional ``acceptance-diagnostics.zip`` (reports only; verified and
  secret-scanned before it is saved)

Statuses: PASS / FAIL / WARNING / NOT_CONFIGURED / NOT_TESTED.
A missing API key is never masked as success.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ai_team.secret_scan import (
    contains_secret_like_text,
    redact_json_text,
    redact_secret_like_text,
)

PASS = "PASS"
FAIL = "FAIL"
WARNING = "WARNING"
NOT_CONFIGURED = "NOT_CONFIGURED"
NOT_TESTED = "NOT_TESTED"

STATUS_ORDER = (PASS, WARNING, NOT_CONFIGURED, NOT_TESTED, FAIL)

# Secrets must never enter the report or the ZIP (C4).
_SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"gho_[A-Za-z0-9]{20,}"),
    re.compile(r"AIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"),  # Telegram bot token
    re.compile(r"(?i)\b(authorization|bearer)\s+[A-Za-z0-9._-]{20,}"),
    re.compile(r"(?i)\b(api[_-]?key|token|secret|password)\s*[=:]\s*"
               r"[\"']?[A-Za-z0-9_./+-]{16,}"),
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _redact(text: str) -> str:
    """Best-effort scrub of anything key-shaped from report details.

    Delegates to the hardened report scrubber (canonical JSON-aware pass plus
    the report-local patterns, applied twice); the old local-only regexes
    missed JSON containers under plural keys (#251 residual).
    """
    return _redact_report_text(str(text))[:1200]


def _contains_any_secret(text: str) -> bool:
    """Canonical detector OR the report-local scanner.

    The two intentionally differ: ``_SECRET_PATTERNS`` also matches a bare
    Telegram bot token, which the canonical assignment/key patterns miss.
    Sanitizing with only the canonical detector would leave such a token in
    the shareable JSON/TXT while the ZIP scanner refuses the archive and its
    error even echoes a prefix of it.
    """
    if contains_secret_like_text(text):
        return True
    return any(pattern.search(text) for pattern in _SECRET_PATTERNS)


def _redact_report_text(text: str) -> str:
    """Canonical redaction plus the report-local patterns, applied twice.

    The local patterns can expose a JSON container that the canonical pass
    wrapped differently, so the two passes alternate until both agree.
    """
    cleaned = redact_secret_like_text(redact_json_text(text))
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)
    cleaned = redact_secret_like_text(redact_json_text(cleaned))
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)
    return cleaned


def _report_held(report: dict[str, Any]) -> dict[str, Any]:
    """Fail-closed replacement for a report that cannot be cleaned."""
    return {
        "schema_version": 1,
        "root": str(report.get("root", "")),
        "generated_at": report.get("generated_at", ""),
        "mode": report.get("mode", {"full": False, "live": False}),
        "checks": [],
        "overall": "FAIL",
        "redacted": True,
        "error": "Отчёт скрыт: в нём обнаружен секретоподобный фрагмент, "
                 "а безопасная очистка не удалась.",
    }


def _sanitize_report(report: dict[str, Any]) -> dict[str, Any]:
    """Canonical redaction before the report is written, printed or zipped.

    Per-check details go through the narrow local ``_redact`` (key-shaped
    patterns only); a spaced passphrase or a JSON container can survive it.
    The report is a shareable diagnostics artifact (and the ZIP is built from
    it), so it must be scrubbed with the canonical detector/redactor before
    it is persisted or shown. Fails closed if cleaning is impossible.
    """
    raw = json.dumps(report, ensure_ascii=False, indent=2)
    if not _contains_any_secret(raw):
        return report
    try:
        cleaned = json.loads(_redact_report_text(raw))
        if not isinstance(cleaned, dict):
            raise ValueError("report is not a JSON object")
    except (TypeError, ValueError, json.JSONDecodeError):
        return _report_held(report)
    if _contains_any_secret(json.dumps(cleaned, ensure_ascii=False)):
        return _report_held(report)
    cleaned["redacted"] = True
    return cleaned


def _run(cmd: list[str], *, cwd: Path | None = None, timeout: int = 60,
         env: dict[str, str] | None = None) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd, cwd=str(cwd) if cwd else None, timeout=timeout,
            capture_output=True, text=True, check=False, env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, f"{type(exc).__name__}: {exc}"
    output = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode, output.strip()


# ── individual offline checks (C1) ───────────────────────────────────────

def check_python() -> tuple[str, str]:
    version = platform.python_version()
    parts = tuple(int(x) for x in version.split(".")[:2])
    if parts >= (3, 11):
        return PASS, f"Python {version}"
    return FAIL, f"Python {version} < 3.11"


def check_git() -> tuple[str, str]:
    code, out = _run(["git", "--version"], timeout=15)
    if code == 0 and out:
        return PASS, out.splitlines()[0][:120]
    return FAIL, f"git недоступен: {_redact(out or 'нет вывода')}"


def check_codex() -> tuple[str, str]:
    codex_bin = shutil.which("codex")
    if not codex_bin:
        return NOT_CONFIGURED, "Codex CLI не найден в PATH"
    code, out = _run([codex_bin, "--version"], timeout=20)
    if code == 0 and out:
        return PASS, out.splitlines()[0][:120]
    return WARNING, f"codex найден, но --version не прошёл: {_redact(out)}"


def check_config_integrity(root: Path) -> tuple[str, str]:
    problems: list[str] = []
    agents = root / "AGENTS.md"
    if not agents.is_file():
        problems.append("нет AGENTS.md")
    codex_dir = root / ".codex"
    if not codex_dir.is_dir():
        problems.append("нет каталога .codex")
    from ai_team.telegram_controller import config_path as tg_config_path
    policy = Path(os.environ.get("XDG_CONFIG_HOME",
                                 Path.home() / ".config")) / "ai-team" / "ai-team-policy.json"
    if policy.exists():
        if policy.is_symlink():
            problems.append("ai-team-policy.json — symlink")
        else:
            try:
                data = json.loads(policy.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    problems.append("политика не объект")
            except (OSError, ValueError) as exc:
                problems.append(f"политика не читается: {type(exc).__name__}")
    tg = tg_config_path()
    if tg.exists() and tg.is_symlink():
        problems.append("telegram-controller.json — symlink")
    if problems:
        return FAIL, "; ".join(problems)[:600]
    return PASS, "AGENTS.md, .codex, политика Router и Telegram-конфиг читаются"


def check_router(root: Path) -> tuple[str, str]:
    from ai_team.router_policy import RouterPolicyError, approved_routes
    roles = ("planner", "reviewer", "tester", "coder")
    counts: dict[str, int] = {}
    unconfigured = 0
    try:
        for role in roles:
            try:
                counts[role] = len(approved_routes(role))
            except RouterPolicyError:
                counts[role] = 0
                unconfigured += 1
    except Exception as exc:  # noqa: BLE001 — corrupt policy is a real failure
        return FAIL, f"политика Router нечитаема: {_redact(str(exc))}"
    total = sum(counts.values())
    detail = ", ".join(f"{r}={n}" for r, n in counts.items())
    if total == 0:
        return (NOT_CONFIGURED,
                f"нет одобренных free-маршрутов ({detail}) — не настроено, не успех")
    if unconfigured:
        return WARNING, f"free-маршруты частично настроены: {detail}"
    return PASS, f"free-маршруты: {detail}"


def check_provider_platform() -> tuple[str, str]:
    from ai_team.provider_platform import ProviderRegistry
    try:
        registry = ProviderRegistry()
        provider_ids = sorted(registry.provider_ids)  # @property -> set
        models = registry.models()
    except Exception as exc:  # noqa: BLE001
        return FAIL, f"реестр провайдеров недоступен: {_redact(str(exc))}"
    if not provider_ids:
        return NOT_CONFIGURED, "провайдеры не зарегистрированы"
    return (PASS,
            f"провайдеров: {len(provider_ids)}, моделей: {len(models)} "
            f"({', '.join(provider_ids[:5])})")


def check_capability(root: Path, capability: str) -> tuple[str, str]:
    from ai_team.route_readiness import capability_readiness
    roles = ("planner", "reviewer", "tester", "coder")
    try:
        report = capability_readiness(root, capability, roles=roles)
    except Exception as exc:  # noqa: BLE001
        return FAIL, f"готовность {capability} не оценена: {_redact(str(exc))}"
    verdict = str(report.get("verdict") or "UNKNOWN")
    reasons = "; ".join(str(r) for r in (report.get("reasons") or [])[:4])
    detail = f"verdict={verdict}" + (f"; {_redact(reasons)}" if reasons else "")
    if verdict == "READY":
        return PASS, detail
    if verdict in {"NO_ROUTE", "NO_KEY", "NOT_CONFIGURED"}:
        return NOT_CONFIGURED, detail
    return WARNING, detail


def check_free_routes_and_keys() -> tuple[str, str]:
    from ai_team.router_policy import RouterPolicyError, approved_routes
    from llm_router import available_keys
    route_count = 0
    try:
        for role in ("planner", "reviewer", "tester", "coder"):
            try:
                route_count += len(approved_routes(role))
            except RouterPolicyError:
                continue
    except Exception as exc:  # noqa: BLE001
        return FAIL, f"маршруты не читаются: {_redact(str(exc))}"
    try:
        key_names = sorted(available_keys())  # names only; values never printed
    except Exception as exc:  # noqa: BLE001
        return FAIL, f"ключи не оценены: {_redact(str(exc))}"
    detail = (f"маршрутов: {route_count}; ключей задано: {len(key_names)}"
              + (f" ({', '.join(key_names[:6])})" if key_names else
                 "; API-ключи не заданы — это не успех и не ошибка"))
    if route_count == 0:
        return NOT_CONFIGURED, detail
    return PASS if key_names else NOT_CONFIGURED, detail


def check_project_intelligence(root: Path) -> tuple[str, str]:
    from ai_team.project_intelligence import profile_path
    path = profile_path(root)
    if not path.exists():
        return WARNING, "профиль Project Intelligence ещё не создан"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return FAIL, f"профиль PI повреждён: {type(exc).__name__}"
    if not isinstance(data, dict):
        return FAIL, "профиль PI не объект"
    return PASS, f"профиль PI читается (полей: {len(data)})"


def check_project_memory(root: Path) -> tuple[str, str]:
    from ai_team.project_memory import ProjectMemoryStore
    try:
        store = ProjectMemoryStore(root)
        entries = store.list_entries()
    except Exception as exc:  # noqa: BLE001
        return FAIL, f"Project Memory недоступна: {_redact(str(exc))}"
    return PASS, f"Project Memory читается (записей: {len(entries)})"


def check_task_store(root: Path) -> tuple[str, str]:
    from ai_team.task_store import TaskStore
    try:
        store = TaskStore(root)
        tasks = store.list()
    except Exception as exc:  # noqa: BLE001
        return FAIL, f"TaskStore недоступен: {_redact(str(exc))}"
    return PASS, f"TaskStore читается (задач: {len(tasks)})"


def check_tool_runtime() -> tuple[str, str]:
    import tempfile
    from ai_team.tool_sets import build_default_registry, policy_for_role
    try:
        registry = build_default_registry()
        with tempfile.TemporaryDirectory() as tmp:
            policy = policy_for_role("coder", Path(tmp))
            names = [s["function"]["name"] for s in registry.schemas_for(policy)]
    except Exception as exc:  # noqa: BLE001
        return FAIL, f"Tool Runtime не собрался: {_redact(str(exc))}"
    if not names:
        return FAIL, "Tool Runtime не выдал ни одного инструмента"
    return PASS, f"инструментов доступно: {len(names)}"


def check_workers(root: Path) -> tuple[str, str]:
    from ai_team.runtime_monitor import RuntimeMonitor
    from ai_team.task_store import TaskStore
    try:
        monitor = RuntimeMonitor(TaskStore(root).directory)
        workers = monitor.read_workers()
    except Exception as exc:  # noqa: BLE001
        return FAIL, f"реестр воркеров недоступен: {_redact(str(exc))}"
    live = sum(1 for w in workers if w.get("alive"))
    return PASS, (f"реестр воркеров читается (всего: {len(workers)}, "
                  f"живых: {live}); восстановление доступно через "
                  "scripts/ai-team recover")


def check_telegram() -> tuple[str, str]:
    from ai_team.telegram_controller import config_path
    path = config_path()
    if not path.exists():
        return NOT_CONFIGURED, "Telegram-контроллер не настроен (нет конфига)"
    try:
        if path.stat().st_mode & 0o077:
            return FAIL, "небезопасные права telegram-controller.json (нужен chmod 600)"
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return FAIL, f"конфиг Telegram нечитаем: {type(exc).__name__}"
    has_token = isinstance(data.get("bot_token"), str) and bool(data.get("bot_token"))
    has_owner = isinstance(data.get("owner_telegram_id"), int)
    if not (has_token and has_owner):
        return FAIL, "в конфиге Telegram нет bot_token/owner_telegram_id"
    return PASS, "конфиг Telegram валиден (токен не выводится); сеть не проверялась"


def check_service_dispatcher(root: Path) -> tuple[str, str]:
    scripts = root / "scripts"
    required = ("ai-team", "ai-team-service", "ai-team-telegram", "health_check.py")
    missing = [name for name in required if not (scripts / name).exists()]
    if missing:
        return FAIL, "нет скриптов: " + ", ".join(missing)
    termux = _is_termux()
    autostart_files = _autostart_files()
    if termux:
        if autostart_files:
            return PASS, (f"Termux обнаружен; автозапуск найден: "
                          f"{', '.join(autostart_files)}")
        return WARNING, "Termux обнаружен, автозапуск не настроен"
    return PASS, "service/dispatcher скрипты на месте; Termux не обнаружен (не это окружение)"


def check_health(root: Path) -> tuple[str, str]:
    script = root / "scripts" / "health_check.py"
    if not script.exists():
        return FAIL, "нет scripts/health_check.py"
    code, out = _run([sys.executable, str(script)], cwd=root, timeout=300)
    tail = " | ".join(out.splitlines()[-3:])[:400]
    if code == 0:
        return PASS, f"health_check exit=0: {_redact(tail)}"
    return FAIL, f"health_check exit={code}: {_redact(tail)}"


def _is_termux() -> bool:
    prefix = os.environ.get("PREFIX", "")
    return "com.termux" in prefix or Path("/data/data/com.termux").exists()


def _autostart_files() -> list[str]:
    found: list[str] = []
    home = Path.home()
    candidates = [
        home / ".termux" / "boot" / "ai-team",
        home / ".config" / "autostart" / "ai-team.desktop",
    ]
    for path in candidates:
        if path.exists():
            found.append(str(path).replace(str(home), "~"))
    return found


# ── live checks (C3): free allow-list only, minimal, bounded ─────────────

def _load_orchestrator():
    """Load the orchestrator module lazily (avoids an import cycle)."""
    import importlib.util
    for module in list(sys.modules.values()):
        file = str(getattr(module, "__file__", "") or "")
        if Path(file).name == "ai_team_orchestrator.py":
            return module
    path = Path(__file__).resolve().parents[1] / ".codex" / "tools" / "ai_team_orchestrator.py"
    spec = importlib.util.spec_from_file_location("ai_team_orchestrator_acceptance", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def _router_ping(root: Path, role: str, *, timeout_seconds: int = 15):
    """ONE minimal tool-calling request on an approved free route (C3)."""
    orchestrator = _load_orchestrator()
    tools = [{
        "type": "function",
        "function": {
            "name": "report_status",
            "description": "Report one short status word.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    }]
    return orchestrator._router_generate_ex(
        root, role, "", "Отвечай одним коротким словом.", 200,
        task_id=None,
        messages=[{"role": "user", "content": "Ответь одним словом: готово"}],
        tools=tools,
        timeout_seconds=timeout_seconds,
    )


def run_live_checks(root: Path, *, timeout_seconds: int = 15) -> dict[str, Any]:
    """Explicit opt-in. Never touches paid routes; never bypasses policy."""
    live: dict[str, Any] = {
        "requested": True,
        "tool_calling": {NOT_TESTED: True, "status": NOT_TESTED,
                         "detail": "не запрашивалось"},
        "vision": {"status": NOT_TESTED, "detail": "не запрашивалось"},
        "android_reboot": {"status": NOT_TESTED,
                           "detail": "физическую перезагрузку Android нельзя "
                                     "проверить из программ — НЕ проверялось"},
    }
    # 1) Tool calling: one minimal request on a free tools-capable route.
    from ai_team.route_readiness import capability_readiness
    roles = ("reviewer", "tester", "planner", "coder")
    picked: str | None = None
    for role in roles:
        try:
            report = capability_readiness(root, "tools", roles=(role,))
        except Exception:  # noqa: BLE001
            continue
        if report.get("verdict") == "READY":
            picked = role
            break
    if picked is None:
        live["tool_calling"] = {
            "status": NOT_CONFIGURED,
            "detail": "нет free-маршрутов с capability 'tools' — пинг не выполнялся",
        }
    else:
        try:
            text, identity, tool_calls, _tin, _tout = _router_ping(
                root, picked, timeout_seconds=timeout_seconds,
            )
            live["tool_calling"] = {
                "status": PASS,
                "detail": (f"маршрут {picked}/{identity} ответил; "
                           f"tool_calls={len(tool_calls or [])}"),
            }
        except Exception as exc:  # noqa: BLE001
            message = _redact(str(exc))
            kind = NOT_CONFIGURED if re.search(
                r"(?i)ключ|key|нет доступного|не настроен|маршрут", message,
            ) else FAIL
            live["tool_calling"] = {"status": kind,
                                    "detail": f"пинг tools не прошёл: {message}"}
    # 2) Vision: one probe on the first READY free vision model.
    try:
        vision_report = capability_readiness(root, "vision", roles=roles)
        from ai_team.route_readiness import probe_ready_model
        if vision_report.get("verdict") == "READY":
            probe = probe_ready_model(vision_report, timeout_seconds=timeout_seconds)
            if probe.get("ok"):
                live["vision"] = {
                    "status": PASS,
                    "detail": f"probe прошёл: {probe.get('model', '?')}",
                }
            elif probe.get("skipped"):
                live["vision"] = {"status": NOT_TESTED,
                                  "detail": str(probe["skipped"])[:300]}
            else:
                live["vision"] = {
                    "status": NOT_CONFIGURED if re.search(
                        r"(?i)ключ|key", str(probe)) else FAIL,
                    "detail": f"probe не прошёл: {_redact(str(probe))}",
                }
        else:
            live["vision"] = {
                "status": NOT_CONFIGURED,
                "detail": (f"vision не READY "
                           f"({vision_report.get('verdict')}) — запрос не выполнялся"),
            }
    except Exception as exc:  # noqa: BLE001
        live["vision"] = {"status": FAIL,
                          "detail": f"vision-проверка упала: {_redact(str(exc))}"}
    # 3) Android reboot: never claimed verified from software diagnostics.
    return live


# ── full mode (C2) ───────────────────────────────────────────────────────

def run_full_checks(root: Path, *, timeout: int = 1800) -> dict[str, Any]:
    started = datetime.now(timezone.utc)
    code, out = _run([sys.executable, "-m", "pytest", "-q"], cwd=root,
                     timeout=timeout)
    duration = (datetime.now(timezone.utc) - started).total_seconds()
    tail_lines = [line for line in out.splitlines() if line.strip()][-12:]
    summary = ""
    for line in reversed(out.splitlines()):
        if re.search(r"\b(passed|failed|error|no tests ran)\b", line):
            summary = line.strip()[:400]
            break
    failures = re.findall(r"^FAILED\s+(\S+)", out, flags=re.MULTILINE)[:40]
    return {
        "exit_code": code,
        "duration_seconds": round(duration, 1),
        "summary": summary or ("no tests ran" if code == 5 else "нет итоговой строки"),
        "failures": failures,
        "counts": {
            "passed": int(m.group(1)) if (m := re.search(r"(\d+) passed", summary)) else 0,
            "failed": int(m.group(1)) if (m := re.search(r"(\d+) failed", summary)) else 0,
            "skipped": int(m.group(1)) if (m := re.search(r"(\d+) skipped", summary)) else 0,
            "errors": int(m.group(1)) if (m := re.search(r"(\d+) errors?", summary)) else 0,
        },
        "output_tail": [_redact(line) for line in tail_lines],
    }


# ── report assembly (C4) ─────────────────────────────────────────────────

def _build_checks(root: Path) -> list[dict[str, Any]]:
    checks: list[tuple[str, str, Callable[[], tuple[str, str]]]] = [
        ("1", "Python", check_python),
        ("2", "Git", check_git),
        ("3", "Codex CLI", check_codex),
        ("4", "Целостность конфигурации", lambda: check_config_integrity(root)),
        ("5", "Router (free-политика)", lambda: check_router(root)),
        ("6", "Provider Platform", check_provider_platform),
        ("7", "Готовность tools и vision",
         lambda: _combined_capability(root)),
        ("8", "Free-маршруты и наличие ключей (факт)",
         check_free_routes_and_keys),
        ("9", "Project Intelligence", lambda: check_project_intelligence(root)),
        ("10", "Project Memory", lambda: check_project_memory(root)),
        ("11", "TaskStore", lambda: check_task_store(root)),
        ("12", "Tool Runtime", check_tool_runtime),
        ("13", "Реестр воркеров и восстановление", lambda: check_workers(root)),
        ("14", "Telegram", check_telegram),
        ("15", "Service/Dispatcher и Termux окружение",
         lambda: check_service_dispatcher(root)),
        ("16", "Health check", lambda: check_health(root)),
    ]
    results: list[dict[str, Any]] = []
    for number, name, fn in checks:
        try:
            status, detail = fn()
        except Exception as exc:  # noqa: BLE001 — a crashing check is a FAIL
            status, detail = FAIL, f"чек упал: {_redact(str(exc))}"
        results.append({"id": number, "name": name, "status": status,
                        "detail": _redact(detail)})
    return results


def _combined_capability(root: Path) -> tuple[str, str]:
    tools_status, tools_detail = check_capability(root, "tools")
    vision_status, vision_detail = check_capability(root, "vision")
    order = {PASS: 0, WARNING: 1, NOT_CONFIGURED: 2, NOT_TESTED: 3, FAIL: 4}
    worst = tools_status if order[tools_status] >= order[vision_status] else vision_status
    return worst, f"tools[{tools_status}]: {tools_detail} | vision[{vision_status}]: {vision_detail}"


def _format_txt(report: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("AI TEAM — ACCEPTANCE REPORT")
    lines.append(f"Создан: {report['generated_at']}")
    lines.append(f"Корень: {report['root']}")
    lines.append(f"Режим: full={report['mode']['full']} live={report['mode']['live']}")
    lines.append("")
    lines.append("ОФФЛАЙН-ПРОВЕРКИ 1–16:")
    for check in report["checks"]:
        lines.append(f"  [{check['status']:>15}] {check['id']}. {check['name']}")
        lines.append(f"                    {check['detail']}")
    if report.get("pytest"):
        pytest_data = report["pytest"]
        lines.append("")
        lines.append("ПОЛНЫЙ PYTEST (--full):")
        lines.append(f"  exit_code={pytest_data['exit_code']} "
                     f"duration={pytest_data['duration_seconds']}s")
        lines.append(f"  {pytest_data['summary']}")
        lines.append(f"  counts={pytest_data['counts']}")
        for failure in pytest_data["failures"][:20]:
            lines.append(f"  FAILED {failure}")
    if report.get("live", {}).get("requested"):
        lines.append("")
        lines.append("LIVE-ПРОВЕРКИ (--live, только free allow-list):")
        for key in ("tool_calling", "vision", "android_reboot"):
            entry = report["live"].get(key) or {}
            lines.append(f"  [{entry.get('status', '?'):>15}] {key}: "
                         f"{entry.get('detail', '')}")
    lines.append("")
    lines.append("ИТОГ: " + report["overall"])
    if report.get("zip"):
        lines.append(f"Диагностика: {report['zip']}")
    return "\n".join(lines) + "\n"


def _env_facts(root: Path) -> dict[str, Any]:
    """Sanitized environment facts for the diagnostics ZIP (no secrets)."""
    try:
        # Единый discovery ключей: сохранённые .env участвуют в проверке
        # присутствия (только имена переменных, значения не читаются).
        from ai_team.config_health import load_local_env
        load_local_env()
    except Exception:  # noqa: BLE001 — диагностика не должна падать
        pass
    return {
        "generated_at": _utc_now(),
        "root": str(root),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "termux": _is_termux(),
        "autostart_files": _autostart_files(),
        "cwd": os.getcwd(),
        "user": os.environ.get("USER") or os.environ.get("USERNAME") or "",
        "env_keys_present": sorted(
            name for name in (
                "OPENROUTER_API_KEY", "GEMINI_API_KEY", "TELEGRAM_BOT_TOKEN",
            ) if os.environ.get(name)
        ),
    }


def _find_secret(text: str) -> str | None:
    for pattern in _SECRET_PATTERNS:
        match = pattern.search(text)
        if match:
            return match.group(0)[:12] + "…"
    if contains_secret_like_text(text):
        return "<secret-like>"
    return None


def build_diagnostics_zip(report: dict[str, Any], out_path: Path) -> dict[str, Any]:
    """C4: sanitized ZIP, verified before saving; aborts on any secret hit."""
    members: dict[str, str] = {
        "acceptance-report.json": json.dumps(report, ensure_ascii=False, indent=2),
        "acceptance-report.txt": _format_txt(report),
        "env-facts.json": json.dumps(_env_facts(Path(report["root"])),
                                     ensure_ascii=False, indent=2),
    }
    for name, content in members.items():
        hit = _find_secret(content)
        if hit:
            return {"ok": False,
                    "error": f"секретоподобная строка в {name}: {hit}"}
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(".zip.tmp")
    with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    # Verify the archive before saving it under the final name.
    try:
        with zipfile.ZipFile(tmp_path) as archive:
            bad = archive.testzip()
            names = set(archive.namelist())
            if bad:
                return {"ok": False, "error": f"повреждён архив: {bad}"}
            if names != set(members):
                return {"ok": False, "error": "неожиданные файлы в архиве"}
            for name in names:
                content = archive.read(name).decode("utf-8", errors="replace")
                hit = _find_secret(content)
                if hit:
                    return {"ok": False,
                            "error": f"секрет в архиве {name}: {hit}"}
    except (OSError, zipfile.BadZipFile) as exc:
        tmp_path.unlink(missing_ok=True)
        return {"ok": False, "error": f"архив не верифицирован: {exc}"}
    tmp_path.replace(out_path)
    return {"ok": True, "path": str(out_path),
            "members": sorted(members)}


def run_acceptance(args: argparse.Namespace) -> int:
    """CLI entry: ``ai-team acceptance [--full] [--live] [--zip] [--out DIR]``."""
    root = Path(args.root) if getattr(args, "root", None) else Path.cwd()
    root = root.resolve()
    full = bool(getattr(args, "full", False))
    live = bool(getattr(args, "live", False))
    want_zip = bool(getattr(args, "zip", False))
    out_dir = Path(args.out) if getattr(args, "out", None) else None
    if out_dir is None:
        from ai_team.task_store import TaskStore
        out_dir = TaskStore(root).directory / "acceptance"
    out_dir.mkdir(parents=True, exist_ok=True)

    report: dict[str, Any] = {
        "schema_version": 1,
        "generated_at": _utc_now(),
        "root": str(root),
        "mode": {"full": full, "live": live},
        "checks": _build_checks(root),
        "overall": "",
    }
    if full:
        report["pytest"] = run_full_checks(root)
    if live:
        report["live"] = run_live_checks(root)

    statuses = {check["status"] for check in report["checks"]}
    pytest_failed = full and report.get("pytest", {}).get("exit_code") != 0
    if FAIL in statuses or pytest_failed:
        report["overall"] = "FAIL"
    elif statuses <= {PASS}:
        report["overall"] = "PASS"
    else:
        report["overall"] = "PASS_WITH_WARNINGS"

    # The report is a shareable diagnostics artifact: scrub it with the
    # canonical detector/redactor before the ZIP and the JSON/TXT files.
    report = _sanitize_report(report)

    if want_zip:
        zip_result = build_diagnostics_zip(report, out_dir / "acceptance-diagnostics.zip")
        report["zip"] = zip_result
        # The ZIP entry is added after the sanitization pass: scrub it too,
        # so a token in the output path (or in the error string) cannot reach
        # the shareable JSON/TXT/stdout.
        report = _sanitize_report(report)
        if not zip_result.get("ok"):
            report["overall"] = "FAIL"
            print(f"Диагностика ZIP НЕ создана: "
                  f"{redact_secret_like_text(str(zip_result.get('error')))}",
                  file=sys.stderr)

    json_path = out_dir / "acceptance-report.json"
    txt_path = out_dir / "acceptance-report.txt"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                         encoding="utf-8")
    txt_path.write_text(_format_txt(report), encoding="utf-8")

    print(_format_txt(report))
    # Paths printed to stdout are scrubbed too: the report may live in a
    # directory whose name is itself secret-like.
    print(f"Отчёт: {redact_secret_like_text(str(json_path))}")
    print(f"Текст: {redact_secret_like_text(str(txt_path))}")
    if report.get("zip", {}).get("ok"):
        print(f"ZIP:   {redact_secret_like_text(str(report['zip']['path']))}")
    elif report.get("zip"):
        print(f"ZIP:   не создана — "
              f"{redact_secret_like_text(str(report['zip'].get('error', 'ошибка')))}",
              file=sys.stderr)
    return 1 if report["overall"] == "FAIL" else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ai-team acceptance")
    parser.add_argument("--root", default=None)
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--zip", action="store_true")
    parser.add_argument("--out", default=None)
    return run_acceptance(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
