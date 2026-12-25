"""Единый механизм загрузки локального окружения и проверки конфигурации.

Один источник правды для компонентов AI Team (CLI, Supervisor, Dispatcher,
Telegram, фоновые процессы):

* ``load_local_env()`` — безопасная загрузка сохранённых ключей из файлов
  ``.env`` (никогда не печатает значения, не перезаписывает уже заданные
  переменные окружения, не перезапрашивает ключи);
* ``provider_key_status()`` — единая проверка наличия ключа провайдера;
* ``role_route_health()`` — честная проверка готовности бесплатного маршрута
  роли (policy ∩ router.json ∩ ключ ∩ cooldown);
* ``preflight_report()`` / ``format_preflight()`` — диагностика до запуска
  Supervisor и задач.

Модуль зависит только от стандартной библиотеки на уровне импорта; тяжёлые
зависимости (llm_router, provider_platform, router_policy) подключаются
лениво, чтобы избежать циклических импортов.
"""
from __future__ import annotations

import os
import re
import threading
from pathlib import Path
from typing import Any

# Порядок поиска файлов с сохранёнными ключами (позже найденный не
# перекрывает ранее заданные переменные окружения).
ENV_FILE_ENV_VAR = "AI_TEAM_ENV_FILE"
MAX_ENV_FILE_BYTES = 64 * 1024

# Легаси-провайдеры встроенного Router (дублирует llm_router.PROVIDERS;
# держим локально, чтобы модуль не импортировал llm_router на верхнем уровне).
LEGACY_KEY_ENV = {
    "openrouter": "OPENROUTER_API_KEY",
    "gemini": "GEMINI_API_KEY",
}

_lock = threading.Lock()
_env_loaded: bool = False
_env_files_loaded: tuple[str, ...] = ()
_env_signature: tuple[Any, ...] | None = None


def env_file_candidates() -> list[Path]:
    """Канонические пути к файлам ключей в порядке приоритета."""
    candidates: list[Path] = []
    explicit = os.environ.get(ENV_FILE_ENV_VAR)
    if explicit:
        candidates.append(Path(explicit).expanduser())
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")).expanduser()
    candidates.append(base / "ai-team" / ".env")
    # Корень установки AI Team (там лежит .env.example из README).
    candidates.append(Path(__file__).resolve().parents[1] / ".env")
    # Уникализируем, сохраняя порядок.
    seen: set[Path] = set()
    unique: list[Path] = []
    for path in candidates:
        if path not in seen:
            seen.add(path)
            unique.append(path)
    return unique


def _parse_env_line(line: str) -> tuple[str, str] | None:
    """Разобрать строку KEY=VALUE. Некорректные строки пропускаются."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    if stripped.startswith("export "):
        stripped = stripped[len("export "):].strip()
    if "=" not in stripped:
        return None
    name, value = stripped.split("=", 1)
    name = name.strip()
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        return None
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        value = value[1:-1]
    if not value:
        return None
    return name, value


def env_file_path() -> Path:
    """Канонический путь к файлу ключей (XDG_CONFIG_HOME/ai-team/.env)."""
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")).expanduser()
    return base / "ai-team" / ".env"


def save_env_value(name: str, value: str) -> str:
    """Безопасно сохранить значение ключа в канонический .env (права 0600).

    Гарантии:
    * значение НИКОГДА не печатается и не возвращается (только статус);
    * существующая запись ``name`` НЕ перезаписывается (статус ``exists``);
    * файл создаётся/дописывается атомарно, права 0600, каталог 0700;
    * некорректные имена/значения (переводы строк, кавычки) отклоняются —
      иначе файл стал бы невалидным для загрузчика.

    Возвращает ``"saved"`` (записано) или ``"exists"`` (уже сохранено,
    не тронуто). Выбрасывает ValueError при некорректных данных.
    """
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name or ""):
        raise ValueError("Некорректное имя переменной окружения.")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Пустое значение ключа.")
    text_value = value.strip()
    if "\n" in value or "\r" in value or '"' in text_value \
            or text_value[:1] in {"'", '"'} or text_value[-1:] in {"'", '"'}:
        raise ValueError(
            "Значение содержит символы, недопустимые в .env "
            "(перевод строки или кавычки) — сохранение отклонено."
        )
    if text_value != text_value.strip() or text_value.startswith("#") \
            or any(ch.isspace() for ch in text_value):
        text_value = '"' + text_value + '"'
    path = env_file_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    if path.is_symlink():
        raise ValueError("Файл .env не должен быть символьной ссылкой.")
    existing = ""
    if path.exists():
        if path.stat().st_size > MAX_ENV_FILE_BYTES:
            raise ValueError("Файл .env слишком большой; сохранение отклонено.")
        existing = path.read_text(encoding="utf-8", errors="replace")
        for line in existing.splitlines():
            parsed = _parse_env_line(line)
            if parsed and parsed[0] == name:
                return "exists"
    import tempfile
    fd, tmp_name = tempfile.mkstemp(prefix=".env.", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            if existing:
                stream.write(existing)
                if not existing.endswith("\n"):
                    stream.write("\n")
            stream.write(f"{name}={text_value}\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
    # Сбросить кэш loader'а: следующий available_keys()/preflight в ЭТОМ
    # процессе подхватит новую запись (уже заданные переменные окружения
    # по-прежнему не перезаписываются).
    global _env_loaded, _env_files_loaded
    with _lock:
        _env_loaded = False
        _env_files_loaded = ()
    return "saved"


def _env_files_signature() -> tuple[Any, ...]:
    """Cheap fingerprint of the existing key files; an edit changes it."""
    signature: list[Any] = []
    for path in env_file_candidates():
        try:
            info = path.stat()
            signature.append((str(path), info.st_mtime_ns, info.st_size))
        except OSError:
            continue
    return tuple(signature)


def load_local_env(*, force: bool = False) -> list[str]:
    """Загрузить сохранённые ключи из .env-файлов в ``os.environ``.

    Гарантии:
    * уже заданные (непустые) переменные окружения НИКОГДА не перезаписываются;
    * значения не печатаются и не возвращаются — возвращаются только пути файлов;
    * повторный вызов ничего не делает (идемпотентность, потокобезопасность);
    * повреждённый/слишком большой файл пропускается, не роняя процесс.
    """
    global _env_loaded, _env_files_loaded, _env_signature
    signature = _env_files_signature()
    with _lock:
        # A long-running Dispatcher must notice a key saved after it started.
        if _env_loaded and not force and set(signature) <= set(_env_signature or ()):
            return list(_env_files_loaded)
        loaded: list[str] = []
        for path in env_file_candidates():
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                if path.stat().st_size > MAX_ENV_FILE_BYTES:
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            applied = False
            for line in text.splitlines():
                parsed = _parse_env_line(line)
                if parsed is None:
                    continue
                name, value = parsed
                current = os.environ.get(name)
                if isinstance(current, str) and current.strip():
                    continue  # приоритет у реального окружения
                os.environ[name] = value
                applied = True
            if applied:
                loaded.append(str(path))
        _env_files_loaded = tuple(loaded)
        _env_loaded = True
        _env_signature = signature
        return list(loaded)


def loaded_env_files() -> list[str]:
    """Пути файлов, из которых уже были загружены ключи (без значений)."""
    return list(_env_files_loaded)


def provider_key_status(provider_id: str) -> tuple[bool, str]:
    """(ключ задан, имя переменной) для провайдера. Значение не читается наружу."""
    load_local_env()
    env_name = ""
    try:
        from ai_team.provider_platform import ProviderRegistry
        registry = ProviderRegistry()
        if provider_id in registry.provider_ids:
            env_name = str(registry.provider(provider_id).get("api_key_env") or "")
    except Exception:  # noqa: BLE001 — каталог опционален; легаси ниже
        env_name = ""
    if not env_name:
        env_name = LEGACY_KEY_ENV.get(provider_id, "")
    if not env_name:
        return False, ""
    value = os.environ.get(env_name)
    return bool(isinstance(value, str) and value.strip()), env_name


def role_route_health(role: str) -> dict[str, Any]:
    """Честная проверка бесплатного маршрута роли без сетевых запросов.

    Возвращает::

        {"role", "policy_ok", "policy_routes", "router_routes", "matched",
         "key_missing", "cooldown", "ready", "problems", "policy_error"}

    ``ready`` истинно только когда есть пара, разрешённая policy И
    присутствующая в router.json, с доступным ключом и без активного
    cooldown. Значения ключей не включаются в результат.
    """
    result: dict[str, Any] = {
        "role": role,
        "policy_ok": False,
        "policy_routes": [],
        "router_routes": [],
        "matched": [],
        "key_missing": [],
        "cooldown": [],
        "ready": False,
        "problems": [],
        "policy_error": "",
    }
    try:
        from ai_team.router_policy import load_policy
        policy = load_policy()
        result["policy_ok"] = True
        entries = policy.get("router_free_routes", {}).get(role, [])
        result["policy_routes"] = [dict(item) for item in entries if isinstance(item, dict)]
    except Exception as exc:  # noqa: BLE001
        result["policy_error"] = f"{type(exc).__name__}: {exc}"
        result["problems"].append(f"policy недоступна ({type(exc).__name__}): {exc}")

    try:
        from llm_router import load_config
        config = load_config()
        result["router_routes"] = [
            dict(item) for item in config.get("roles", {}).get(role, [])
            if isinstance(item, dict)
        ]
    except Exception as exc:  # noqa: BLE001
        result["problems"].append(f"router.json недоступен ({type(exc).__name__})")

    policy_pairs = {
        (str(item.get("provider")), str(item.get("model")))
        for item in result["policy_routes"]
        if item.get("provider") and item.get("model")
    }
    router_pairs = {
        (str(item.get("provider")), str(item.get("model")))
        for item in result["router_routes"]
        if item.get("provider") and item.get("model")
    }
    matched = policy_pairs & router_pairs
    result["matched"] = [
        {"provider": provider, "model": model} for provider, model in sorted(matched)
    ]
    if not result["policy_routes"]:
        result["problems"].append(
            f"для роли {role} нет подтверждённых бесплатных маршрутов в policy"
        )
    elif not result["router_routes"]:
        result["problems"].append(
            f"для роли {role} нет маршрутов в router.json (set-route)"
        )
    elif not matched:
        result["problems"].append(
            f"маршруты policy и router.json роли {role} не совпадают"
        )

    try:
        from ai_team.router_cooldowns import route_retry_at
    except Exception:  # noqa: BLE001
        route_retry_at = None  # type: ignore[assignment]
    import time as _time
    now = _time.time()
    keyed_count = 0
    ready_count = 0
    for pair in sorted(matched):
        provider, model = pair
        ok, env_name = provider_key_status(provider)
        if not ok:
            result["key_missing"].append(
                {"provider": provider, "model": model, "env": env_name}
            )
        else:
            keyed_count += 1
        in_cooldown = False
        if route_retry_at is not None:
            try:
                retry_at = route_retry_at(provider, model, now)
            except Exception:  # noqa: BLE001
                retry_at = None
            if retry_at is not None and retry_at > now:
                in_cooldown = True
                result["cooldown"].append(
                    {"provider": provider, "model": model,
                     "retry_in_seconds": round(retry_at - now, 1)}
                )
        if ok and not in_cooldown:
            ready_count += 1
    if ready_count > 0:
        result["ready"] = True
    if result["key_missing"]:
        names = ", ".join(item["env"] or "?" for item in result["key_missing"])
        result["problems"].append(f"не задан API-ключ: {names}")
    if result["cooldown"]:
        if keyed_count > 0 and ready_count == 0:
            result["problems"].append("все совпавшие маршруты в cooldown")
        elif ready_count > 0:
            result["problems"].append(
                f"часть маршрутов в cooldown ({len(result['cooldown'])}/{len(matched)})"
            )
        else:
            result["problems"].append("маршруты в cooldown")
    return result


def only_cooling_down(health: dict[str, Any]) -> bool:
    """True when a role is set up correctly and only waits out a provider limit."""
    missing = {(item["provider"], item["model"]) for item in health.get("key_missing") or []}
    return not health.get("ready") and any(
        (item["provider"], item["model"]) not in missing
        for item in health.get("cooldown") or []
    )


def auth_error_recovered(role: str) -> bool:
    """Помогает ли текущая конфигурация снова после ошибки Auth/Config?

    Используется диспетчером/watcher'ом, чтобы задача с устаревшей
    ошибкой ``HTTP 401``/«ключ не настроен» не оставалась навсегда в
    intervention после того, как владелец починил ключ или policy.
    Возвращает True при наличии хотя бы одного совпавшего маршрута с ключом.
    """
    try:
        health = role_route_health(role)
    except Exception:  # noqa: BLE001
        return False
    matched = health.get("matched") or []
    missing_pairs = {
        (item.get("provider"), item.get("model"))
        for item in (health.get("key_missing") or [])
        if isinstance(item, dict)
    }
    return any(
        (item.get("provider"), item.get("model")) not in missing_pairs
        for item in matched
        if isinstance(item, dict)
    )


def preflight_report() -> dict[str, Any]:
    """Сводка конфигурации до запуска Supervisor/задач. Без сетевых запросов."""
    report: dict[str, Any] = {
        "env_files": [],
        "key_names": [],
        "policy_ok": False,
        "policy_error": "",
        "policy_missing": False,
        "router_ok": False,
        "roles": {},
        "paid_roles": [],
        "errors": [],
        "warnings": [],
        "verdict": "ok",
    }
    report["env_files"] = load_local_env()
    # Только ИМЕНА переменных; значения никогда не покидают модуль.
    names = set(LEGACY_KEY_ENV.values())
    try:
        from ai_team.provider_platform import configured_key_names
        names |= set(configured_key_names())
    except Exception:  # noqa: BLE001
        pass
    report["key_names"] = sorted(
        name for name in names
        if isinstance(os.environ.get(name), str) and os.environ.get(name, "").strip()
    )
    try:
        from ai_team.router_policy import load_policy, policy_path
        load_policy()
        report["policy_ok"] = True
        report["policy_missing"] = not policy_path().is_file()
        if report["policy_missing"]:
            report["warnings"].append(
                "бесплатные маршруты ещё не настроены: python llm_router.py setup-free")
    except Exception as exc:  # noqa: BLE001
        report["policy_error"] = f"{type(exc).__name__}: {exc}"
        report["errors"].append(f"AI Team policy: {report['policy_error']}")
    try:
        from llm_router import load_config, ROLES
        load_config()
        report["router_ok"] = True
        roles = tuple(ROLES)
    except Exception as exc:  # noqa: BLE001
        report["errors"].append(f"router.json: {type(exc).__name__}: {exc}")
        roles = ("general", "planner", "coder", "reviewer", "tester")
    try:
        from llm_router import load_config as _lc
        report["paid_roles"] = list(_lc().get("paid_roles") or [])
    except Exception:  # noqa: BLE001
        pass
    for role in roles:
        health = role_route_health(role)
        report["roles"][role] = health
        if not health["ready"]:
            for problem in health["problems"]:
                entry = f"{role}: {problem}"
                if entry not in report["warnings"]:
                    report["warnings"].append(entry)
    if not report["key_names"]:
        report["warnings"].append(
            "API-ключи не найдены ни в окружении, ни в .env "
            f"({ENV_FILE_ENV_VAR}, XDG config, корень установки)"
        )
    if report["errors"]:
        report["verdict"] = "errors"
    elif report["warnings"]:
        report["verdict"] = "warnings"
    return report


def format_preflight(report: dict[str, Any] | None = None) -> list[str]:
    """Человекочитаемые строки диагностики (без значений секретов)."""
    if report is None:
        report = preflight_report()
    lines = ["Конфигурация AI Team (локальная проверка, без сети):"]
    env_files = report.get("env_files") or []
    if env_files:
        lines.append("  ключи загружены из: " + ", ".join(env_files))
    else:
        lines.append("  файлы .env с ключами не найдены")
    key_names = report.get("key_names") or []
    lines.append(
        "  заданные ключи: " + (", ".join(key_names) if key_names else "нет")
    )
    if report.get("policy_missing"):
        lines.append("  policy: файла ещё нет (создаёт llm_router.py setup-free)")
    elif report.get("policy_ok"):
        lines.append("  policy: прочитана")
    else:
        lines.append(f"  policy: ОШИБКА — {report.get('policy_error') or 'неизвестная'}")
    lines.append(
        "  router.json: " + ("прочитан" if report.get("router_ok") else "ОШИБКА")
    )
    paid = report.get("paid_roles") or []
    if paid:
        lines.append(
            "  платные роли (только явное разрешение владельца): " + ", ".join(paid)
        )
    for role, health in (report.get("roles") or {}).items():
        mark = "OK" if health.get("ready") else "не готов"
        lines.append(f"  {role}: {mark}")
        for problem in health.get("problems") or []:
            lines.append(f"    - {problem}")
    for warning in report.get("warnings") or []:
        if ":" not in warning or warning not in "\n".join(lines):
            lines.append(f"  предупреждение: {warning}")
    for error in report.get("errors") or []:
        lines.append(f"  ошибка: {error}")
    lines.append(
        "Проверка локальная; API-запросы не выполнялись, значения ключей не выводились."
    )
    return lines
