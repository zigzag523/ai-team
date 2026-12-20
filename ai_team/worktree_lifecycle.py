"""Crash-aware binding between persistent tasks and isolated Git worktrees.

This module is deliberately opt-in: it does not dispatch tasks, invoke models,
resume quota-paused work, merge branches, or delete worktrees.
"""
from __future__ import annotations

import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from ai_team.task_store import TaskStore
from ai_team.worktrees import WorktreeError, WorktreeHeadMismatchError, WorktreeManager

FULL_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{40,64}$")
WORKTREE_RECORD_VERSION = 1


class WorktreeLifecycleError(RuntimeError):
    """A task/worktree transition could not be proven safe."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _current_head_commit(root: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--verify", "HEAD^{commit}"],
            text=True, capture_output=True, timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    value = proc.stdout.strip().lower()
    return value if FULL_COMMIT_RE.fullmatch(value) else None


def _source_has_uncommitted_changes(project_root: Path) -> bool:
    """Mirror WorktreeManager's source cleanliness gate before writing intent."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(project_root), "status", "--porcelain=v1", "--untracked-files=all"],
            text=True, capture_output=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise WorktreeLifecycleError("Не удалось проверить исходный Git checkout.") from None
    if proc.returncode != 0:
        raise WorktreeLifecycleError("Git не смог подтвердить состояние исходного checkout.")
    return bool(proc.stdout.strip())


def _uncommitted_paths(worktree_path: Path) -> list[str]:
    """Non-ignored uncommitted paths (gitignored artifacts never count).

    Uses the NUL-terminated format so unicode names stay raw and match
    ``orchestrator.git_status_paths`` exactly — reconcile compares these
    lists against recorded ``after_paths``.
    """
    try:
        proc = subprocess.run(
            [
                "git", "-C", str(worktree_path), "status", "--porcelain=v1", "-z",
                "--untracked-files=all",
            ],
            text=True, capture_output=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise WorktreeLifecycleError("Не удалось проверить полный статус worktree.") from None
    if proc.returncode != 0:
        raise WorktreeLifecycleError("Git не смог подтвердить состояние полного статуса.")
    from ai_team.worktrees import porcelain_z_paths
    return porcelain_z_paths(proc.stdout)


def _has_uncommitted_files(worktree_path: Path) -> bool:
    """Include ignored files when deciding whether a newly-created tree is safe."""
    try:
        proc = subprocess.run(
            [
                "git", "-C", str(worktree_path), "status", "--porcelain=v1",
                "--untracked-files=all", "--ignored=traditional",
            ],
            text=True, capture_output=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise WorktreeLifecycleError("Не удалось проверить полный статус worktree.") from None
    if proc.returncode != 0:
        raise WorktreeLifecycleError("Git не смог подтвердить полный статус worktree.")
    return bool(proc.stdout.strip())


class WorktreeLifecycle:
    """Persist intent and enforce the immutable task-worktree HEAD contract.

    This lifecycle allows file edits but no task-created commits: the worktree
    HEAD must remain equal to TaskStore.baseline_commit. There is currently no
    trusted commit-acceptance transition in the execution architecture.
    Recovery may promote a creating record only when the task baseline, manager
    metadata, actual Git HEAD, identity, and clean state agree. Ambiguities are
    retained as needs_review; no filesystem cleanup is attempted.
    """

    def __init__(self, store: TaskStore, manager: WorktreeManager):
        if store.root != manager.root:
            raise WorktreeLifecycleError("TaskStore и WorktreeManager относятся к разным проектам.")
        self.store = store
        self.manager = manager

    def _identity(self, task_id: str, base_commit: str) -> dict:
        return {
            "schema_version": WORKTREE_RECORD_VERSION,
            "task_id": task_id,
            "project_root": str(self.store.root),
            "path": str(self.manager.worktrees_directory / task_id),
            "branch": "ai-team/task-" + task_id,
            "base_commit": base_commit.lower(),
        }

    @staticmethod
    def _matches(record: dict, actual: dict) -> bool:
        return (
            all(actual.get(key) == record.get(key) for key in (
                "task_id", "project_root", "path", "branch", "base_commit",
            ))
            and (
                "head_commit" not in actual
                or actual.get("head_commit") == record.get("base_commit")
            )
        )

    def prepare(self, task_id: str, base_commit: str) -> dict:
        """Create a worktree for an approved planned task, recording intent first."""
        if not isinstance(base_commit, str) or FULL_COMMIT_RE.fullmatch(base_commit) is None:
            raise WorktreeLifecycleError("Для worktree требуется полный SHA commit.")
        item = self.store.load(task_id)
        if item.get("status") != "planned" or not str(item.get("plan", "")).strip():
            raise WorktreeLifecycleError("Worktree можно подготовить только для задачи со статусом planned и сохранённым планом.")
        pinned_commit = item.get("baseline_commit")
        if not isinstance(pinned_commit, str) or pinned_commit != base_commit.lower():
            raise WorktreeLifecycleError(
                "Base commit worktree не совпадает с commit, на котором создана задача; создание запрещено."
            )
        if _current_head_commit(self.store.root) != pinned_commit:
            raise WorktreeLifecycleError(
                "Git HEAD изменился после планирования; создавать worktree от устаревшего состояния запрещено."
            )
        if _source_has_uncommitted_changes(self.store.root):
            raise WorktreeLifecycleError(
                "Исходный checkout изменён. Сначала проверь/сохрани изменения владельца; worktree не создан."
            )
        if item.get("worktree") is not None:
            raise WorktreeLifecycleError("У задачи уже есть состояние worktree; повторное создание запрещено.")

        record = self._identity(task_id, base_commit)
        record.update({
            "state": "creating",
            "updated_at": _now(),
            "issue": None,
        })
        item["worktree"] = record
        self.store.save(item)

        # The intent is now durable. Any failure below deliberately leaves it
        # in place so a later reconcile can inspect Git without deleting data.
        try:
            created = self.manager.create(task_id, base_commit)
            inspected = self.manager.inspect(task_id, expected_commit=pinned_commit)
            if not self._matches(record, created) or not self._matches(record, inspected):
                raise WorktreeLifecycleError("Git worktree не совпал с сохранённым намерением.")
            if inspected.get("dirty") or _has_uncommitted_files(Path(record["path"])):
                raise WorktreeLifecycleError("Новый worktree содержит tracked, untracked или ignored файлы; автоматическое подключение запрещено.")
        except WorktreeLifecycleError:
            raise
        except Exception:
            raise WorktreeLifecycleError(
                "Создание worktree не подтверждено. Намерение сохранено; проверь состояние через reconcile."
            ) from None

        latest = self.store.load(task_id)
        current = latest.get("worktree")
        if current != record:
            raise WorktreeLifecycleError(
                "Запись задачи изменилась во время создания worktree; состояние оставлено для ручной сверки."
            )
        ready = dict(record)
        ready["state"] = "ready"
        ready["updated_at"] = _now()
        latest["worktree"] = ready
        self.store.save(latest)
        return ready

    def _needs_review(self, task_id: str, issue: str) -> dict:
        latest = self.store.load(task_id)
        record = latest.get("worktree")
        if not isinstance(record, dict):
            raise WorktreeLifecycleError("В задаче отсутствует журнал worktree.")
        changed = dict(record)
        changed["state"] = "needs_review"
        changed["issue"] = issue
        changed["updated_at"] = _now()
        latest["worktree"] = changed
        self.store.save(latest)
        return changed

    def reconcile(self, task_id: str) -> dict:
        """Reconcile a pending binding; never auto-resume, remove, or overwrite."""
        item = self.store.load(task_id)
        record = item.get("worktree")
        if not isinstance(record, dict):
            raise WorktreeLifecycleError("У задачи нет сохранённого состояния worktree.")
        if record["state"] == "needs_review":
            return record

        trusted_commit = item.get("baseline_commit")
        if (
            not isinstance(trusted_commit, str)
            or FULL_COMMIT_RE.fullmatch(trusted_commit) is None
            or trusted_commit.lower() != record.get("base_commit")
        ):
            return self._needs_review(task_id, "identity_mismatch")

        try:
            # TaskStore's immutable baseline is the trust anchor. Never let a
            # rewritten manager metadata file bless a reset to another commit.
            actual = self.manager.inspect(
                task_id, expected_commit=trusted_commit.lower()
            )
        except WorktreeHeadMismatchError:
            return self._needs_review(task_id, "head_mismatch")
        except WorktreeError:
            return self._needs_review(task_id, "worktree_unverifiable")

        if actual.get("head_commit") != trusted_commit.lower():
            return self._needs_review(task_id, "head_mismatch")
        if not self._matches(record, actual):
            return self._needs_review(task_id, "identity_mismatch")

        if record["state"] == "creating":
            if item.get("status") != "planned":
                return self._needs_review(task_id, "unexpected_task_state")
            try:
                has_changes = actual.get("dirty") or _has_uncommitted_files(Path(record["path"]))
            except WorktreeLifecycleError:
                return self._needs_review(task_id, "worktree_unverifiable")
            if has_changes:
                return self._needs_review(task_id, "unexpected_changes")
            ready = dict(record)
            ready["state"] = "ready"
            ready["issue"] = None
            ready["updated_at"] = _now()
            item["worktree"] = ready
            self.store.save(item)
            return ready

        # For an already-ready task, dirty files are expected after execution
        # starts. A planned task must still be clean — except a repair cycle,
        # which legitimately re-enters planned with the executor's own
        # recorded changes in the worktree; anything else is foreign drift.
        if item.get("status") == "planned":
            recorded = set(item.get("after_paths") or [])
            if not recorded:
                try:
                    has_changes = (
                        actual.get("dirty")
                        or _has_uncommitted_files(Path(record["path"]))
                    )
                except WorktreeLifecycleError:
                    return self._needs_review(task_id, "worktree_unverifiable")
                if has_changes:
                    return self._needs_review(task_id, "unexpected_changes")
            else:
                try:
                    current = set(_uncommitted_paths(Path(record["path"])))
                except WorktreeLifecycleError:
                    return self._needs_review(task_id, "worktree_unverifiable")
                if current != recorded:
                    return self._needs_review(task_id, "unexpected_changes")
        return record
