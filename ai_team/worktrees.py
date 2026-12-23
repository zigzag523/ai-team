"""Safe, opt-in Git worktree lifecycle for isolated AI Team task execution.

This module deliberately does not enable parallel dispatch. It provides a
small, fail-closed primitive that a later dispatcher can use after it has
validated task scope, quota policy, and integration conflicts.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

TASK_ID_RE = re.compile(r"^[a-f0-9]{10}$")


def porcelain_z_paths(output: str) -> list[str]:
    """Extract repo-relative paths from ``git status --porcelain=v1 -z``.

    The NUL-terminated format keeps non-ASCII filenames raw (no C-quoting),
    which the line format cannot be trusted to do: ``git status`` quotes
    Cyrillic/unicode paths like ``"\320\275..."``, breaking every later
    path comparison against plan-authored (unquoted) names.  For renames
    and copies the first field already carries the destination path and the
    following NUL field holds the original — we keep the destination,
    matching the historical ``split(" -> ")`` semantics.
    """
    paths: list[str] = []
    fields = output.split("\0")
    index = 0
    while index < len(fields):
        entry = fields[index]
        index += 1
        if len(entry) < 4:
            continue
        status = entry[:2]
        relative = entry[3:]
        if "R" in status or "C" in status:
            index += 1  # original path field of a rename/copy
        if relative:
            paths.append(relative)
    return sorted(set(paths))
BRANCH_PREFIX = "ai-team/task-"
SCHEMA_VERSION = 1
GIT_TIMEOUT_SECONDS = 30


class WorktreeError(RuntimeError):
    """A worktree operation was unsafe or could not be completed."""


class WorktreeHeadMismatchError(WorktreeError):
    """The worktree HEAD no longer matches its trusted task commit."""


def _run_git(root: Path, *args: str, timeout: int = GIT_TIMEOUT_SECONDS) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args],
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise WorktreeError("Не удалось выполнить безопасную Git-операцию.") from None
    if proc.returncode != 0:
        # Git stderr can contain local paths and user-controlled content.
        raise WorktreeError(f"Git-операция завершилась с кодом {proc.returncode}.")
    return proc.stdout.strip()


def _project_root(path: Path) -> Path:
    candidate = path.expanduser().resolve()
    if not candidate.is_dir():
        raise WorktreeError("Каталог проекта недоступен.")
    output = _run_git(candidate, "rev-parse", "--show-toplevel")
    root = Path(output).resolve()
    if not root.is_dir():
        raise WorktreeError("Корень Git-проекта недоступен.")
    return root


def _ensure_private_directory(path: Path) -> None:
    # Refuse symlinks in the managed path; never chmod or write through one.
    cursor = Path(path.anchor)
    for part in path.parts[1:]:
        cursor = cursor / part
        if cursor.exists() and cursor.is_symlink():
            raise WorktreeError("Каталоги состояния не должны содержать symlink.")
        cursor.mkdir(exist_ok=True, mode=0o700)
        if cursor.is_symlink() or not cursor.is_dir():
            raise WorktreeError("Небезопасный каталог состояния.")
    os.chmod(path, 0o700)


class WorktreeManager:
    """Manage only worktrees created and recorded by this manager.

    Worktrees live outside the project, under the user's private state
    directory. Cleanup never force-removes dirty worktrees and never deletes
    their branches; completed branches remain available for owner review.
    """

    def __init__(self, project_root: Path, state_home: Path | None = None):
        self.root = _project_root(project_root)
        base = state_home or Path(
            os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")
        )
        base = base.expanduser().absolute()
        digest = hashlib.sha256(str(self.root).encode("utf-8")).hexdigest()[:20]
        self.directory = base / "ai-team" / "worktrees" / digest
        _ensure_private_directory(self.directory)
        self.worktrees_directory = self.directory / "trees"
        _ensure_private_directory(self.worktrees_directory)
        self.lock_path = self.directory / ".manager.lock"

    @contextmanager
    def _lock(self) -> Iterator[None]:
        if not hasattr(os, "O_NOFOLLOW"):
            raise WorktreeError("Платформа не поддерживает безопасное открытие lock-файлов.")
        flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
        fd = None
        try:
            fd = os.open(self.lock_path, flags, 0o600)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise WorktreeError("Файл блокировки worktree небезопасен.")
            os.fchmod(fd, 0o600)
        except OSError:
            if fd is not None:
                os.close(fd)
            raise WorktreeError("Не удалось безопасно открыть lock worktree.") from None
        except WorktreeError:
            if fd is not None:
                os.close(fd)
            raise
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _metadata_path(self, task_id: str) -> Path:
        if not isinstance(task_id, str) or TASK_ID_RE.fullmatch(task_id) is None:
            raise WorktreeError("Некорректный ID задачи для worktree.")
        return self.directory / f"{task_id}.json"

    def _read_metadata(self, task_id: str) -> dict:
        path = self._metadata_path(task_id)
        if not hasattr(os, "O_NOFOLLOW"):
            raise WorktreeError("Платформа не поддерживает безопасное чтение metadata.")
        fd = None
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                raise WorktreeError("Файл metadata worktree имеет небезопасный тип или права.")
            if info.st_size > 16_384:
                raise WorktreeError("Метаданные worktree превышают допустимый размер.")
            with os.fdopen(fd, "r", encoding="utf-8") as stream:
                fd = None
                raw = stream.read(16_385)
            if len(raw) > 16_384:
                raise WorktreeError("Метаданные worktree превышают допустимый размер.")
            value = json.loads(raw)
        except (OSError, UnicodeError, json.JSONDecodeError):
            raise WorktreeError("Метаданные worktree повреждены или недоступны.") from None
        finally:
            if fd is not None:
                os.close(fd)
        if (
            not isinstance(value, dict)
            or value.get("schema_version") != SCHEMA_VERSION
            or value.get("task_id") != task_id
            or value.get("project_root") != str(self.root)
            or value.get("branch") != BRANCH_PREFIX + task_id
            or not isinstance(value.get("path"), str)
            or not isinstance(value.get("base_commit"), str)
            or re.fullmatch(r"[0-9a-f]{40,64}", value["base_commit"]) is None
        ):
            raise WorktreeError("Метаданные worktree не прошли проверку.")
        tree = Path(value["path"])
        try:
            tree.resolve().relative_to(self.worktrees_directory.resolve())
        except (OSError, ValueError):
            raise WorktreeError("Путь worktree выходит за пределы каталога AI Team.") from None
        if tree.is_symlink():
            raise WorktreeError("Путь worktree не должен быть symlink.")
        return value

    def _write_metadata(self, metadata_path: Path, value: dict) -> None:
        """Atomically persist metadata; callers preserve Git side effects on failure."""
        fd, temporary = tempfile.mkstemp(
            prefix=".worktree-", suffix=".tmp", dir=self.directory
        )
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(value, stream, ensure_ascii=False, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, metadata_path)
        except OSError:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

    def create(self, task_id: str, base_commit: str) -> dict:
        """Create a dedicated task branch from an exact commit.

        The source checkout must be clean. No existing worktree or branch is
        overwritten. The commit is resolved and pinned before creation.
        """
        metadata_path = self._metadata_path(task_id)
        if not isinstance(base_commit, str) or re.fullmatch(r"[0-9a-fA-F]{40,64}", base_commit) is None:
            raise WorktreeError("Нужен полный SHA commit для создания worktree.")
        with self._lock():
            if metadata_path.exists() or metadata_path.is_symlink():
                raise WorktreeError("Для этой задачи worktree уже зарегистрирован.")
            status = _run_git(self.root, "status", "--porcelain=v1", "--untracked-files=all")
            if status:
                raise WorktreeError("Исходное рабочее дерево не чистое; создание worktree запрещено.")
            resolved = _run_git(self.root, "rev-parse", "--verify", f"{base_commit}^{{commit}}")
            if resolved.lower() != base_commit.lower():
                raise WorktreeError("Git разрешил SHA в другой commit; создание остановлено.")
            branch = BRANCH_PREFIX + task_id
            branch_check = subprocess.run(
                ["git", "-C", str(self.root), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
                capture_output=True, check=False, timeout=10,
            )
            if branch_check.returncode == 0:
                raise WorktreeError("Ветка задачи уже существует; она не будет перезаписана.")
            if branch_check.returncode != 1:
                raise WorktreeError("Не удалось проверить существование ветки задачи.")
            tree = self.worktrees_directory / task_id
            if tree.exists() or tree.is_symlink():
                raise WorktreeError("Путь назначения уже существует; он не будет перезаписан.")
            _run_git(self.root, "worktree", "add", "-b", branch, "--", str(tree), resolved)
            actual_root = _project_root(tree)
            actual_branch = _run_git(tree, "branch", "--show-current")
            actual_commit = _run_git(tree, "rev-parse", "HEAD")
            if actual_root != tree.resolve() or actual_branch != branch or actual_commit != resolved:
                raise WorktreeError("Созданный worktree не прошёл проверку идентичности.")
            value = {
                "schema_version": SCHEMA_VERSION,
                "task_id": task_id,
                "project_root": str(self.root),
                "path": str(tree),
                "branch": branch,
                "base_commit": resolved,
            }
            try:
                self._write_metadata(metadata_path, value)
            except OSError:
                # Keep the worktree and branch. A crash here is ambiguous and
                # reconcile must require manual review rather than recreating it.
                raise WorktreeError(
                    "Worktree создан, но metadata не записались; каталог сохранён для ручного восстановления."
                ) from None
            return value

    def inspect(self, task_id: str, expected_commit: str | None = None) -> dict:
        """Verify identity, pinned HEAD, and dirty state for an owned worktree.

        expected_commit should be the immutable baseline from TaskStore.
        The manager metadata pin is checked as well, so changing metadata and
        resetting the worktree together cannot bypass the lifecycle's anchor.
        This lifecycle intentionally does not accept task-created commits.
        """
        with self._lock():
            value = self._read_metadata(task_id)
            tree = Path(value["path"])
            if not tree.is_dir():
                raise WorktreeError("Зарегистрированный worktree отсутствует.")
            if _project_root(tree) != tree.resolve():
                raise WorktreeError("Корень зарегистрированного worktree не совпадает.")
            if _run_git(tree, "branch", "--show-current") != value["branch"]:
                raise WorktreeError("Ветка зарегистрированного worktree изменилась.")

            trusted_commit = value["base_commit"]
            if expected_commit is not None:
                if (
                    not isinstance(expected_commit, str)
                    or re.fullmatch(r"[0-9a-fA-F]{40,64}", expected_commit) is None
                ):
                    raise WorktreeError("Не задан доверенный полный SHA commit задачи.")
                trusted_commit = expected_commit.lower()
                if value["base_commit"] != trusted_commit:
                    raise WorktreeHeadMismatchError(
                        "HEAD worktree не совпадает с доверенным commit задачи."
                    )

            actual_head = _run_git(tree, "rev-parse", "--verify", "HEAD^{commit}").lower()
            if actual_head != trusted_commit:
                raise WorktreeHeadMismatchError(
                    "Фактический HEAD worktree изменился относительно commit задачи."
                )

            value = dict(value)
            value["head_commit"] = actual_head
            value["dirty"] = bool(_run_git(tree, "status", "--porcelain=v1", "--untracked-files=all"))
            return value

    def remove(self, task_id: str, expected_commit: str) -> None:
        """Remove a clean worktree only against its trusted task baseline.

        expected_commit must come from the immutable TaskStore baseline,
        never from this manager mutable metadata. Requiring it prevents a
        caller from legitimizing a reset simply by rewriting base_commit.
        """
        if (
            not isinstance(expected_commit, str)
            or re.fullmatch(r"[0-9a-fA-F]{40,64}", expected_commit) is None
        ):
            raise WorktreeError("Для удаления нужен доверенный полный SHA commit задачи.")
        trusted_commit = expected_commit.lower()

        with self._lock():
            value = self._read_metadata(task_id)
            if value["base_commit"] != trusted_commit:
                raise WorktreeHeadMismatchError(
                    "Metadata worktree не совпадает с доверенным commit задачи; удаление запрещено."
                )
            tree = Path(value["path"])
            if not tree.is_dir() or _project_root(tree) != tree.resolve():
                raise WorktreeError("Нельзя подтвердить идентичность worktree; удаление запрещено.")
            if _run_git(tree, "branch", "--show-current") != value["branch"]:
                raise WorktreeError("Ветка worktree изменилась; удаление запрещено.")
            actual_head = _run_git(tree, "rev-parse", "--verify", "HEAD^{commit}").lower()
            if actual_head != trusted_commit:
                raise WorktreeHeadMismatchError(
                    "HEAD worktree изменился относительно доверенного commit задачи; удаление запрещено."
                )
            # Include ignored files: Git may otherwise delete them during worktree removal.
            if _run_git(tree, "status", "--porcelain=v1", "--untracked-files=all", "--ignored"):
                raise WorktreeError("Worktree содержит изменения; удаление без потери данных запрещено.")
            _run_git(self.root, "worktree", "remove", "--", str(tree))
            metadata = self._metadata_path(task_id)
            if metadata.is_symlink() or not metadata.is_file():
                raise WorktreeError("Worktree удалён, но metadata изменились; проверьте состояние вручную.")
            metadata.unlink()

    def remove_forced_verified(
        self, task_id: str, expected_commit: str, *, patch_sha256: str,
    ) -> None:
        """Force-remove only after the caller proved the saved patch equals the
        worktree diff. Used by explicit cleanup after durable export; branches
        and refs are never deleted.
        """
        if not isinstance(patch_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", patch_sha256):
            raise WorktreeError("Нужен SHA256 сохранённого патча для подтверждённой очистки.")
        with self._lock():
            value = self._read_metadata(task_id)
            if value["base_commit"] != expected_commit.lower():
                raise WorktreeHeadMismatchError("Metadata не совпадает с baseline; принудительная очистка запрещена.")
            tree = Path(value["path"])
            if not tree.is_dir() or _project_root(tree) != tree.resolve():
                raise WorktreeError("Нельзя подтвердить идентичность worktree; очистка запрещена.")
            if _run_git(tree, "branch", "--show-current") != value["branch"]:
                raise WorktreeError("Ветка worktree изменилась; очистка запрещена.")
            actual_head = _run_git(tree, "rev-parse", "--verify", "HEAD^{commit}").lower()
            if actual_head != value["base_commit"]:
                raise WorktreeHeadMismatchError("HEAD изменился; принудительная очистка запрещена.")
            _run_git(self.root, "worktree", "remove", "--force", "--", str(tree))
            metadata = self._metadata_path(task_id)
            if metadata.is_symlink() or not metadata.is_file():
                raise WorktreeError("Worktree удалён, но metadata изменились; проверьте вручную.")
            metadata.unlink()
