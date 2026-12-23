"""Durable, owner-gated worktree result lifecycle.

The workflow is deliberately conservative:

* ``record_task_result`` exports a patch plus metadata after a successful review;
* ``apply_result`` requires an explicit confirmation, verifies the target baseline
  and patch hash, and applies the patch without committing or merging;
* ``cleanup_task`` removes only a clean, pinned worktree whose patch is intact.

No function merges into ``main``, deletes a branch, or removes dirty worktrees.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ai_team.task_store import TaskStore
from ai_team.worktrees import WorktreeError, WorktreeManager, porcelain_z_paths

RESULT_SCHEMA_VERSION = 1
FULL_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{40,64}$")


class WorktreeResultError(RuntimeError):
    """A result/promotion/cleanup operation could not be proven safe."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _git(root: Path, *args: str, check: bool = True, timeout: int = 30) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args],
            text=True, capture_output=True, timeout=timeout, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise WorktreeResultError("Не удалось выполнить Git-операцию.") from None
    if check and proc.returncode != 0:
        raise WorktreeResultError("Git-операция завершилась с ошибкой.")
    return proc.stdout


def _is_git_repo(root: Path) -> bool:
    try:
        out = _git(root, "rev-parse", "--show-toplevel", check=False).strip()
    except WorktreeResultError:
        return False
    return bool(out)


def _head(root: Path) -> str:
    return _git(root, "rev-parse", "--verify", "HEAD^{commit}").strip().lower()


def _status_paths(root: Path) -> list[str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain=v1", "-z", "--untracked-files=all"],
            text=True, capture_output=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise WorktreeResultError("Не удалось прочитать git status.") from None
    if proc.returncode != 0:
        raise WorktreeResultError("Git не смог подтвердить состояние рабочего дерева.")
    return porcelain_z_paths(proc.stdout)


def _is_clean(root: Path) -> bool:
    return not _status_paths(root)


def _diff_patch(source: Path, paths: list[str]) -> str:
    """Build a binary-safe patch for tracked changes and untracked new files."""
    tracked_names = {
        path for path in _git(source, "diff", "--name-only", "-z", "HEAD").split("\0") if path
    }
    parts: list[str] = []
    tracked_diff = _git(source, "diff", "--binary", "HEAD")
    if tracked_diff.strip():
        parts.append(tracked_diff)
    for path in paths:
        if path in tracked_names:
            continue
        candidate = source / path
        if candidate.is_dir():
            continue
        if not candidate.exists():
            # Deletions are already included by git diff HEAD.
            continue
        proc = subprocess.run(
            ["git", "-C", str(source), "diff", "--no-index", "--binary", "/dev/null", path],
            text=True, capture_output=True, check=False, timeout=30,
        )
        # git diff --no-index returns 1 when differences exist; its stdout is the patch.
        if proc.returncode not in {0, 1}:
            raise WorktreeResultError("Не удалось собрать diff для нового файла.")
        if proc.stdout.strip():
            parts.append(proc.stdout)
    if not parts:
        raise WorktreeResultError("Для задачи нет изменений, которые можно сохранить.")
    return "".join(parts)


def _results_dir(root: Path) -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")).expanduser()
    path = base / "ai-team" / "results"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise WorktreeResultError("Каталог результатов не должен быть symlink.")
    os.chmod(path, 0o700)
    return path


def _patch_path(root: Path, task_id: str) -> Path:
    if not isinstance(task_id, str) or not re.fullmatch(r"[a-f0-9]{10}", task_id):
        raise WorktreeResultError("Некорректный ID задачи.")
    return _results_dir(root) / f"{task_id}.patch"


def _sha256(data: str) -> str:
    return hashlib.sha256(data.encode("utf-8", errors="surrogatepass")).hexdigest()


def record_task_result(
    root: Path, item: dict, workspace_root: Path, *,
    source: str = "auto",
) -> dict:
    """Export a reviewed task's final diff and persist a ready-to-apply record.

    The task must be reviewed and free of scope violations. The patch is written
    with owner-only permissions; the worktree is not modified.
    """
    store = TaskStore(root)
    latest = store.load(item["id"])
    if latest.get("status") != "reviewed":
        raise WorktreeResultError("Сохранять результат можно только после ревью (status=reviewed).")
    if latest.get("result_state") in {"applied", "cleaned"}:
        return latest
    if latest.get("unexpected_paths") or latest.get("preexisting_paths_modified_during_task") or latest.get("disappeared_from_status_paths"):
        raise WorktreeResultError(
            "Нельзя сохранить результат: есть изменения вне scope, изменённые пользовательские "
            "файлы или исчезнувшие пути. Сначала проверь и очисти их вручную."
        )
    paths = [str(p) for p in (latest.get("new_or_changed_paths") or [])]
    if not paths:
        raise WorktreeResultError("В задаче нет новых/изменённых путей для сохранения.")

    if latest.get("worktree") is not None:
        manager = WorktreeManager(root)
        try:
            inspected = manager.inspect(
                latest["id"], expected_commit=latest.get("baseline_commit")
            )
        except (WorktreeError, KeyError) as exc:
            raise WorktreeResultError(f"Worktree не подтверждён: {exc}") from None
        source = Path(inspected["path"])
        baseline = str(inspected["base_commit"]).lower()
    else:
        if latest.get("isolate") is True:
            raise WorktreeResultError("Для изолированной задачи отсутствует worktree; результат не сохранён.")
        source = Path(workspace_root).resolve()
        baseline = str(latest.get("baseline_commit") or _head(source)).lower()

    if not FULL_COMMIT_RE.fullmatch(baseline):
        raise WorktreeResultError("Некорректный baseline commit; результат не сохранён.")
    try:
        actual_head = _head(source)
    except WorktreeResultError as exc:
        raise WorktreeResultError(f"Не удалось получить HEAD worktree/source: {exc}") from None
    if actual_head != baseline:
        raise WorktreeResultError("HEAD worktree/source не совпадает с baseline; результат не сохранён.")
    actual = set(_status_paths(source))
    if actual != set(paths):
        missing = sorted(set(paths) - actual)
        extra = sorted(actual - set(paths))
        raise WorktreeResultError(
            "Фактический статус не совпадает с сохранёнными путями "
            f"(extra={extra[:20]}, missing={missing[:20]}); результат не сохранён."
        )
    try:
        patch = _diff_patch(source, paths)
    except WorktreeResultError as exc:
        raise WorktreeResultError(
            f"{exc}; head={_head(source)}; paths={paths}; "
            f"status={_status_paths(source)}"
        ) from None
    patch_path = _patch_path(root, latest["id"])
    temporary = patch_path.with_suffix(".tmp")
    temporary.write_text(patch, encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, patch_path)
    os.chmod(patch_path, 0o600)

    latest.update({
        "schema_version": int(latest.get("schema_version") or 1),
        "result_state": "ready_to_apply",
        "result_patch": str(patch_path),
        "result_patch_sha256": _sha256(patch),
        "result_paths": paths,
        "result_baseline_commit": baseline,
        "result_source": source if isinstance(source, str) else str(source),
        "result_finalized_at": _now(),
        "result_schema": RESULT_SCHEMA_VERSION,
        "result_error": "",
    })
    store.save(latest)
    return latest


def _load_ready_result(root: Path, task_id: str) -> tuple[dict, Path, dict]:
    store = TaskStore(root)
    item = store.load(task_id)
    if item.get("result_state") not in {"ready_to_apply", "applied"}:
        raise WorktreeResultError("Результат не сохранён как ready_to_apply; сначала выполните review/record.")
    patch_path = Path(str(item.get("result_patch") or ""))
    if not patch_path.is_file():
        raise WorktreeResultError("Файл патча результата отсутствует; применение запрещено.")
    data = patch_path.read_text(encoding="utf-8", errors="surrogatepass")
    digest = _sha256(data)
    if digest != str(item.get("result_patch_sha256") or ""):
        raise WorktreeResultError("Хеш патча не совпадает; применение запрещено (патч изменён/повреждён).")
    if not FULL_COMMIT_RE.fullmatch(str(item.get("result_baseline_commit") or "")):
        raise WorktreeResultError("В записи результата нет корректного baseline commit.")
    return item, patch_path, {"sha256": digest, "paths": list(item.get("result_paths") or [])}


def validate_apply_result(root: Path, task_id: str, target_root: Path) -> dict:
    """Dry-run promotion: verify target baseline/clean state and patch applicability."""
    item, patch_path, meta = _load_ready_result(root, task_id)
    target_root = Path(target_root).resolve()
    if not _is_git_repo(target_root):
        raise WorktreeResultError("Куда применяется результат: не Git-репозиторий.")
    target_head = _head(target_root)
    baseline = str(item.get("result_baseline_commit") or "").lower()
    if target_head != baseline:
        raise WorktreeResultError(
            f"Целевой репозиторий не на baseline (target={target_head}, expected={baseline})."
        )
    if not _is_clean(target_root):
        raise WorktreeResultError("Целевое рабочее дерево не чистое.")
    check = subprocess.run(
        ["git", "-C", str(target_root), "apply", "--check", "--whitespace=nowarn", str(patch_path)],
        text=True, capture_output=True, timeout=30, check=False,
    )
    if check.returncode != 0:
        detail = (check.stderr or check.stdout).strip().splitlines()[:8]
        raise WorktreeResultError("Патч не применяется к цели: " + "; ".join(detail)[:1000])
    return {
        "task_id": task_id,
        "ok": True,
        "target": str(target_root),
        "baseline_commit": baseline,
        "paths": meta["paths"],
        "patch": str(patch_path),
        "patch_sha256": meta["sha256"],
    }


def apply_result(
    root: Path, task_id: str, target_root: Path, *,
    confirmed: bool,
) -> dict:
    """Explicitly apply a saved patch to a clean target; never commit/merge."""
    if not confirmed:
        raise WorktreeResultError("Применение результата требует явного подтверждения (confirmed=True).")
    item, patch_path, meta = _load_ready_result(root, task_id)
    target_root = Path(target_root).resolve()
    if not _is_git_repo(target_root):
        raise WorktreeResultError("Куда применяется результат: не Git-репозиторий.")
    target_head = _head(target_root)
    baseline = str(item.get("result_baseline_commit") or "").lower()
    if target_head != baseline:
        raise WorktreeResultError(
            "Целевой репозиторий не на том baseline, что и результат: "
            f"target={target_head}, expected={baseline}. Применение остановлено."
        )
    if not _is_clean(target_root):
        raise WorktreeResultError("Целевое рабочее дерево не чистое; применение остановлено, чтобы не смешать изменения.")
    check = subprocess.run(
        ["git", "-C", str(target_root), "apply", "--check", "--whitespace=nowarn", str(patch_path)],
        text=True, capture_output=True, timeout=30, check=False,
    )
    if check.returncode != 0:
        detail = (check.stderr or check.stdout).strip().splitlines()[:5]
        raise WorktreeResultError("Патч не применяется к цели (конфликт/несовместимый baseline): "
                                  + "; ".join(detail)[:800])
    applied = subprocess.run(
        ["git", "-C", str(target_root), "apply", "--whitespace=nowarn", str(patch_path)],
        text=True, capture_output=True, timeout=30, check=False,
    )
    if applied.returncode != 0:
        raise WorktreeResultError("Git apply завершился с ошибкой; изменения не считаются применёнными.")
    item = dict(item)
    item["result_state"] = "applied"
    item["result_applied_at"] = _now()
    item["result_applied_root"] = str(target_root)
    item["result_applied_paths"] = meta["paths"]
    TaskStore(root).save(item)
    return item


def cleanup_task(root: Path, task_id: str) -> dict:
    """Remove a clean, pinned worktree after its patch is preserved.

    Refuses dirty/unfinished/missing-patch cases. The branch is never deleted.
    Repeated cleanup is idempotent once the item is already cleaned and the patch
    remains intact.
    """
    store = TaskStore(root)
    item = store.load(task_id)
    if item.get("result_state") == "cleaned":
        patch_path = Path(str(item.get("result_patch") or ""))
        if patch_path.is_file() and _sha256(patch_path.read_text(encoding="utf-8", errors="surrogatepass")) == str(item.get("result_patch_sha256") or ""):
            return item
        raise WorktreeResultError("Повторная очистка невозможна: патч результата отсутствует/повреждён.")
    if item.get("status") not in {"reviewed", "executed"} and item.get("result_state") not in {"ready_to_apply", "applied"}:
        raise WorktreeResultError("Очистка возможна только для завершённой ревью-задачи.")
    if item.get("result_state") not in {"ready_to_apply", "applied"}:
        raise WorktreeResultError("Сначала сохраните результат (ready_to_apply) и проверьте его.")
    item, patch_path, meta = _load_ready_result(root, task_id)
    record = item.get("worktree")
    if not isinstance(record, dict):
        raise WorktreeResultError("У задачи нет worktree; очистка не требуется/невозможна.")
    manager = WorktreeManager(root)
    try:
        inspected = manager.inspect(task_id, expected_commit=item.get("result_baseline_commit"))
    except (WorktreeError, KeyError) as exc:
        raise WorktreeResultError(f"Worktree не подтверждён; очистка запрещена: {exc}") from None
    if inspected.get("dirty"):
        if set(_status_paths(Path(record["path"]))) != set(meta["paths"]):
            raise WorktreeResultError(
                "В worktree появились/исчезли пути после сохранения результата; очистка запрещена."
            )
        if _sha256(_diff_patch(Path(record["path"]), meta["paths"])) != str(item.get("result_patch_sha256") or ""):
            raise WorktreeResultError("Текущий diff не совпадает с сохранённым патчем; очистка запрещена.")
        manager.remove_forced_verified(
            task_id, str(item.get("result_baseline_commit")),
            patch_sha256=str(item.get("result_patch_sha256")),
        )
    else:
        manager.remove(task_id, str(item.get("result_baseline_commit")))
    item = dict(item)
    item["result_state"] = "cleaned"
    item["result_cleaned_at"] = _now()
    item["result_worktree_removed"] = True
    item["result_patch_preserved"] = True
    store.save(item)
    return item


def result_status(root: Path, task_id: str) -> dict:
    item = TaskStore(root).load(task_id)
    patch = Path(str(item.get("result_patch") or ""))
    return {
        "task_id": task_id,
        "status": item.get("status"),
        "result_state": item.get("result_state") or "not_saved",
        "baseline_commit": item.get("result_baseline_commit") or item.get("baseline_commit"),
        "worktree": bool(item.get("worktree")),
        "patch": str(patch) if patch.is_file() else "",
        "patch_sha256": item.get("result_patch_sha256") or "",
        "paths": list(item.get("result_paths") or item.get("new_or_changed_paths") or []),
        "result_error": item.get("result_error") or "",
    }