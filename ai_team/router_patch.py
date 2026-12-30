"""Fail-closed validation and application of text-only Router unified diffs.

Router is a text generator, not a filesystem/terminal agent. This module validates
its proposed patch locally, stages it in a temporary directory, runs safe static
checks, and only writes to the project when the owner invokes the apply command.
"""
from __future__ import annotations

import ast
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path, PurePosixPath

MAX_PATCH_CHARS = 35_000
MAX_PATCH_FILES = 8
MAX_PATCH_FILE_BYTES = 1_000_000
MAX_CHANGED_LINES = 1_200
PATCHABLE_SUFFIXES = {".py", ".md", ".toml", ".txt", ".json", ".yaml", ".yml", ".js", ".html", ".css", ".sql"}
# Канонические паттерны (ai_team.secret_scan): единый источник вместо
# локальной копии, которая разошлась (здесь отсутствовал xox-паттерн).
from ai_team.secret_scan import (
    SECRET_PATTERNS as _SECRET_PATTERNS,
    contains_secret_like_text,
)


class RouterPatchError(RuntimeError):
    """A Router-generated patch failed local safety or correctness checks."""


def _secret_like(text: str) -> bool:
    # Shared canonical detector (#165) plus the raw patterns.
    return contains_secret_like_text(text) or any(
        pattern.search(text) for pattern in _SECRET_PATTERNS
    )


def _safe_relpath(value: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 240:
        raise RouterPatchError("Патч содержит пустой или слишком длинный путь.")
    if value.startswith("/") or "\\" in value or any(ord(ch) < 32 for ch in value):
        raise RouterPatchError("Абсолютные пути, обратные слеши и управляющие символы запрещены.")
    if PurePosixPath(value).name.lower() == "llm_router.py" or value.lower() == ".codex/config.toml":
        raise RouterPatchError(f"Ключевая конфигурация Router/Codex защищена: {value}")
    if not re.fullmatch(r"[A-Za-z0-9_.\-/]+", value):
        raise RouterPatchError("Пути с пробелами или специальными символами не поддерживаются в Router patch.")
    pure = PurePosixPath(value)
    if any(part in {"", ".", ".."} for part in value.split("/")) or pure.is_absolute():
        raise RouterPatchError(f"Недопустимый путь в патче: {value}")
    suffix = Path(value).suffix.lower()
    if suffix not in PATCHABLE_SUFFIXES:
        raise RouterPatchError(f"Тип файла не разрешён для Router patch: {value}")
    lowered_parts = [part.lower() for part in pure.parts]
    name = lowered_parts[-1]
    protected_parts = {"secret_store", "cookies", "sessions", "private_logs", "logs", ".git"}
    if any(part in protected_parts for part in lowered_parts):
        raise RouterPatchError(f"Защищённый путь запрещён: {value}")
    if any(token in name for token in ("cookie", "credential", "token", "secret", "password")):
        raise RouterPatchError(f"Имя файла похоже на приватные данные: {value}")
    if name in {"assistant.db", "credentials.json", "session.json", "auth.json"}:
        raise RouterPatchError(f"Файл с учётными данными запрещён: {value}")
    if name.startswith(".env") or name.endswith(".env") or ".env." in name:
        raise RouterPatchError(f"Файл окружения запрещён: {value}")
    if any(part in name for part in ("cookie", "credential", "token", "secret")):
        raise RouterPatchError(f"Файл с потенциально секретным именем запрещён: {value}")
    if name.endswith((".log", ".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm")):
        raise RouterPatchError(f"Журналы и базы данных запрещены: {value}")
    return value


def _path_target(root: Path, rel: str) -> Path:
    root = root.resolve()
    target = root / rel
    cursor = root
    parts = Path(rel).parts
    for index, part in enumerate(parts):
        cursor = cursor / part
        if cursor.is_symlink():
            raise RouterPatchError(f"Путь проходит через symlink: {rel}")
        if index < len(parts) - 1 and cursor.exists() and not cursor.is_dir():
            raise RouterPatchError(f"Компонент пути не является каталогом: {rel}")
    try:
        target.resolve(strict=False).relative_to(root)
    except ValueError:
        raise RouterPatchError(f"Путь выходит за пределы проекта: {rel}") from None
    if target.exists() and not target.is_file():
        raise RouterPatchError(f"Путь не является обычным файлом: {rel}")
    return target


def target_hashes(root: Path, paths: list[str]) -> dict[str, str | None]:
    result: dict[str, str | None] = {}
    for raw in paths:
        rel = _safe_relpath(raw)
        target = _path_target(root, rel)
        if not target.exists():
            result[rel] = None
            continue
        if target.stat().st_size > MAX_PATCH_FILE_BYTES:
            raise RouterPatchError(f"Файл слишком большой для Router patch: {rel}")
        data = target.read_bytes()
        try:
            decoded = data.decode("utf-8")
        except UnicodeDecodeError:
            raise RouterPatchError(f"Файл не является UTF-8 текстом: {rel}") from None
        if _secret_like(decoded):
            raise RouterPatchError(f"В файле {rel} обнаружен фрагмент, похожий на секрет; Router не вызывается.")
        result[rel] = hashlib.sha256(data).hexdigest()
    return result


def _parse_patch(patch_text: str, allowed_paths: list[str], baseline_paths: list[str]) -> list[str]:
    if not isinstance(patch_text, str) or not patch_text.strip():
        raise RouterPatchError("Router вернул пустой патч.")
    if len(patch_text) > MAX_PATCH_CHARS:
        raise RouterPatchError("Патч превышает лимит 35 000 символов.")
    if _secret_like(patch_text):
        raise RouterPatchError("В патче обнаружен текст, похожий на секрет.")
    if "```" in patch_text:
        raise RouterPatchError("Патч должен быть чистым unified diff без Markdown-ограждений.")
    if any(ord(ch) < 32 and ch not in "\n\r\t" for ch in patch_text) or "\x7f" in patch_text:
        raise RouterPatchError("Управляющие символы в патче запрещены.")

    lines = patch_text.splitlines()
    starts = [i for i, line in enumerate(lines) if line.startswith("diff --git ")]
    if not starts or any(line.strip() for line in lines[:starts[0]]):
        raise RouterPatchError("Ожидался unified diff, начинающийся с 'diff --git'.")
    if len(starts) > MAX_PATCH_FILES:
        raise RouterPatchError(f"Патч может затрагивать не более {MAX_PATCH_FILES} файлов.")

    allowed = set(allowed_paths)
    baseline = set(baseline_paths)
    touched: list[str] = []
    changed_lines = 0
    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else len(lines)
        block = lines[start:end]
        match = re.fullmatch(r"diff --git a/([^\s]+) b/([^\s]+)", block[0])
        if not match:
            raise RouterPatchError("Неподдерживаемый заголовок diff; путь должен быть обычным repo-relative именем.")
        old_path, new_path = match.groups()
        old_rel, new_rel = _safe_relpath(old_path), _safe_relpath(new_path)
        if old_rel != new_rel:
            raise RouterPatchError("Переименование файлов через Router patch запрещено.")
        rel = old_rel
        if rel not in allowed:
            raise RouterPatchError(f"Патч затрагивает путь вне разрешённого плана: {rel}")
        if rel in baseline:
            raise RouterPatchError(f"Патч затрагивает файл, изменённый до задачи: {rel}")
        if rel in touched:
            raise RouterPatchError(f"Файл повторяется в патче: {rel}")
        touched.append(rel)

        if any(line.startswith(("GIT binary patch", "Binary files ", "deleted file mode ", "old mode ", "new mode ", "rename from ", "rename to ", "copy from ", "copy to ", "similarity index ", "dissimilarity index ", "Submodule ")) for line in block):
            raise RouterPatchError("Бинарные патчи, удаления, переименования и смена режима файла запрещены.")
        for line in block:
            if line.startswith("index "):
                fields = line.split()
                if fields and fields[-1] in {"120000", "160000"}:
                    raise RouterPatchError("Изменения symlink и Git submodule запрещены.")
        old_headers = [line for line in block if line.startswith("--- ")]
        new_headers = [line for line in block if line.startswith("+++ ")]
        if len(old_headers) != 1 or len(new_headers) != 1:
            raise RouterPatchError(f"Для {rel} нужны ровно одни заголовки --- и +++.")
        old_header, new_header = old_headers[0][4:], new_headers[0][4:]
        if old_header == "/dev/null":
            if new_header != f"b/{rel}":
                raise RouterPatchError(f"Некорректный заголовок нового файла: {rel}")
            if "new file mode 100644" not in block:
                raise RouterPatchError("Новый файл должен иметь обычный режим 100644.")
        elif old_header == f"a/{rel}" and new_header == f"b/{rel}":
            if "new file mode 100644" in block:
                raise RouterPatchError(f"Файл {rel} одновременно объявлен новым и существующим.")
        else:
            raise RouterPatchError(f"Удаление или нестандартное изменение заголовков запрещено: {rel}")
        if not any(line.startswith("@@ ") for line in block):
            raise RouterPatchError(f"В diff для {rel} отсутствуют hunks.")
        changed_lines += sum(1 for line in block if line.startswith(("+", "-")) and not line.startswith(("+++", "---")))
        if changed_lines > MAX_CHANGED_LINES:
            raise RouterPatchError(f"Патч превышает лимит {MAX_CHANGED_LINES} изменённых строк.")
    return touched


def _run_git_apply(stage_root: Path, patch_text: str, check_only: bool) -> None:
    # `_router_generate` returns stripped text; a unified diff whose final
    # hunk line lacks a terminating LF is rejected by `git apply` as a
    # "corrupt patch". Add only the missing transport newline.
    if patch_text and not patch_text.endswith("\n"):
        patch_text += "\n"
    args = ["git", "apply", "--whitespace=nowarn"]
    if check_only:
        args.append("--check")
    args.append("-")
    try:
        proc = subprocess.run(
            args, cwd=stage_root, input=patch_text, text=True,
            capture_output=True, timeout=20, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RouterPatchError(f"Локальная проверка diff не выполнена ({exc.__class__.__name__}).") from None
    if proc.returncode != 0:
        # Git diagnostics can include filenames but never expose provider stderr or project file contents.
        detail = (proc.stderr or proc.stdout or "неизвестная ошибка").strip().splitlines()
        safe_detail = detail[-1][:240] if detail else "неизвестная ошибка"
        raise RouterPatchError(f"git apply {'--check' if check_only else ''} отклонил патч: {safe_detail}")


def _static_checks(root: Path, paths: list[str]) -> list[str]:
    checks: list[str] = []
    node = shutil.which("node")
    try:
        import tomllib  # Python 3.11+
    except ImportError:
        tomllib = None  # type: ignore[assignment]
    for rel in paths:
        target = _path_target(root, rel)
        if not target.is_file():
            raise RouterPatchError(f"После применения файл не найден: {rel}")
        raw = target.read_bytes()
        if len(raw) > MAX_PATCH_FILE_BYTES:
            raise RouterPatchError(f"Результат слишком большой: {rel}")
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise RouterPatchError(f"После патча {rel} перестал быть UTF-8 текстом.") from None
        if _secret_like(content):
            raise RouterPatchError(f"После патча в {rel} обнаружен текст, похожий на секрет.")
        suffix = target.suffix.lower()
        if suffix == ".py":
            try:
                ast.parse(content, filename=rel)
            except SyntaxError as exc:
                raise RouterPatchError(f"Python syntax check не пройден для {rel}, строка {exc.lineno}.") from None
            checks.append(f"AST OK: {rel}")
        elif suffix == ".json":
            try:
                json.loads(content)
            except json.JSONDecodeError as exc:
                raise RouterPatchError(f"JSON check не пройден для {rel}, строка {exc.lineno}.") from None
            checks.append(f"JSON OK: {rel}")
        elif suffix == ".toml" and tomllib is not None:
            try:
                tomllib.loads(content)
            except Exception as exc:
                raise RouterPatchError(f"TOML check не пройден для {rel} ({exc.__class__.__name__}).") from None
            checks.append(f"TOML OK: {rel}")
        elif suffix == ".js" and node:
            try:
                proc = subprocess.run([node, "--check", str(target)], cwd=root, text=True,
                                      capture_output=True, timeout=20, check=False)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise RouterPatchError(f"Node syntax check не выполнен для {rel} ({exc.__class__.__name__}).") from None
            if proc.returncode != 0:
                raise RouterPatchError(f"JavaScript syntax check не пройден для {rel}.")
            checks.append(f"Node syntax OK: {rel}")
        elif suffix == ".js":
            checks.append(f"Node отсутствует — JS syntax check пропущен: {rel}")
        else:
            checks.append(f"UTF-8/secret check OK: {rel}")
    return checks


def validate_and_stage_patch(
    root: Path,
    patch_text: str,
    allowed_paths: list[str],
    baseline_paths: list[str],
    expected_hashes: dict[str, str | None] | None = None,
) -> tuple[list[str], dict[str, bytes], list[str]]:
    """Validate a diff and return validated output bytes without touching project files."""
    paths = _parse_patch(patch_text, allowed_paths, baseline_paths)
    current_hashes = target_hashes(root, paths)
    if expected_hashes is not None:
        for rel in paths:
            if expected_hashes.get(rel) != current_hashes.get(rel):
                raise RouterPatchError(f"Файл {rel} изменился после подготовки патча; нужен новый diff.")
    with tempfile.TemporaryDirectory(prefix="ai-team-router-patch-") as temp_dir:
        stage = Path(temp_dir)
        for rel in paths:
            source = _path_target(root, rel)
            if source.exists():
                target = stage / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
        _run_git_apply(stage, patch_text, check_only=True)
        _run_git_apply(stage, patch_text, check_only=False)
        checks = _static_checks(stage, paths)
        outputs: dict[str, bytes] = {}
        for rel in paths:
            output = (stage / rel).read_bytes()
            if len(output) > MAX_PATCH_FILE_BYTES:
                raise RouterPatchError(f"После патча файл слишком большой: {rel}")
            outputs[rel] = output
        return paths, outputs, checks


def apply_router_patch(
    root: Path,
    patch_text: str,
    allowed_paths: list[str],
    baseline_paths: list[str],
    expected_hashes: dict[str, str | None],
) -> tuple[list[str], list[str]]:
    """Revalidate, stage, then apply only the approved textual patch to project files."""
    paths, staged_outputs, checks = validate_and_stage_patch(
        root, patch_text, allowed_paths, baseline_paths, expected_hashes
    )
    root = root.resolve()
    originals: dict[str, bytes | None] = {}
    for rel in paths:
        target = _path_target(root, rel)
        originals[rel] = target.read_bytes() if target.exists() else None
    # Recheck exact base hashes immediately before the write to reduce race windows.
    if target_hashes(root, paths) != {rel: expected_hashes.get(rel) for rel in paths}:
        raise RouterPatchError("Файлы изменились непосредственно перед применением; запись отменена.")
    try:
        _run_git_apply(root, patch_text, check_only=True)
        _run_git_apply(root, patch_text, check_only=False)
        for rel in paths:
            target = _path_target(root, rel)
            if not target.is_file() or target.read_bytes() != staged_outputs[rel]:
                raise RouterPatchError(f"Фактический результат не совпал с проверенной копией: {rel}")
        # Static checks on the actual files are repeated after write.
        checks.extend(_static_checks(root, paths))
    except Exception:
        # Roll back only paths owned by this patch. Never touch unrelated project files.
        for rel, original in originals.items():
            target = _path_target(root, rel)
            if original is None:
                if target.exists() and target.is_file() and not target.is_symlink():
                    target.unlink()
            else:
                target.write_bytes(original)
        raise
    return paths, checks
