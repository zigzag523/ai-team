"""Regressions for the launch-readiness fixes (setup, paid safety, recovery)."""
from __future__ import annotations

import importlib.util
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import llm_router  # noqa: E402
from ai_team import config_health, dispatcher, free_setup, router_policy, supervisor  # noqa: E402
from ai_team.provider_platform import ProviderRegistry  # noqa: E402
from ai_team.router_errors import RouterRateLimitError  # noqa: E402
from ai_team.supervision import pid_identity, pid_is_alive  # noqa: E402
from ai_team.task_store import TaskStore  # noqa: E402

KEYS = ("OPENROUTER_API_KEY", "GEMINI_API_KEY", "GROQ_API_KEY", "PAID_API_KEY")


def _orchestrator():
    spec = importlib.util.spec_from_file_location(
        "launch_orchestrator", ROOT / ".codex/tools/ai_team_orchestrator.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def private_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AI_TEAM_ENV_FILE", str(tmp_path / "keys.env"))
    monkeypatch.delenv("AI_TEAM_ALLOW_PAID", raising=False)
    for name in KEYS:
        monkeypatch.setenv(name, "")
    monkeypatch.setattr(config_health, "_env_loaded", False)
    monkeypatch.setattr(config_health, "_env_signature", None)
    return tmp_path


# -- one-step free setup ------------------------------------------------------

def test_setup_makes_every_role_ready_and_is_repeatable(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("GROQ_API_KEY", "k")
    first = free_setup.setup_free_routes()
    assert first["registered"] == ["groq"]
    assert ProviderRegistry().provider("groq")["billing_type"] == "free"
    for role in llm_router.ROLES:
        assert config_health.role_route_health(role)["ready"]
        assert llm_router.load_config()["roles"][role][0]["model"] == "openrouter/free"
    second = free_setup.setup_free_routes()
    assert not second["registered"]
    assert not any(info["added"] for info in second["roles"].values())


def test_setup_keeps_owner_routes_and_adds_only_the_requested_provider(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    mine = {"provider": "gemini", "model": "gemini-3.5-flash-lite"}
    for role in llm_router.ROLES:
        router_policy.allow_route(role, **mine)
        llm_router.add_route(role, **mine)
    free_setup.setup_free_routes()
    assert llm_router.load_config()["roles"]["planner"] == [mine]
    free_setup.setup_free_routes(add_provider="openrouter")
    assert llm_router.load_config()["roles"]["planner"] == [
        mine, {"provider": "openrouter", "model": "openrouter/free"}]


def test_setup_never_replaces_a_damaged_policy(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    path = router_policy.policy_path()
    path.parent.mkdir(parents=True)
    path.write_text("{broken")
    assert free_setup.run_setup() == 1
    assert path.read_text() == "{broken"
    assert not llm_router.config_path().exists()


def test_setup_without_keys_explains_the_next_step(capsys):
    assert free_setup.run_setup() == 1
    assert "setup-free --key" in capsys.readouterr().out


def test_running_process_sees_a_key_saved_later(private_home):
    assert config_health.provider_key_status("openrouter")[0] is False
    (private_home / "keys.env").write_text("OPENROUTER_API_KEY=later\n")
    assert config_health.provider_key_status("openrouter")[0] is True


def test_missing_policy_is_not_reported_as_read():
    text = "\n".join(config_health.format_preflight())
    assert "policy: прочитана" not in text and "setup-free" in text


def test_limit_pause_is_not_a_missing_setup(monkeypatch):
    from ai_team.router_cooldowns import mark_route_failed
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    free_setup.setup_free_routes()
    mark_route_failed("openrouter", "openrouter/free", 429)
    assert config_health.only_cooling_down(config_health.role_route_health("planner"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    assert not config_health.only_cooling_down(config_health.role_route_health("planner"))


# -- paid routes --------------------------------------------------------------

@pytest.mark.parametrize("consent", [None, "0", "true", "1"])
def test_free_limit_never_continues_on_a_paid_route_without_consent(
        monkeypatch, tmp_path, consent):
    """Role + provider approval alone must not turn a free 429 into spending."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("PAID_API_KEY", "k")
    if consent is not None:
        monkeypatch.setenv("AI_TEAM_ALLOW_PAID", consent)
    free_setup.setup_free_routes()
    registry = ProviderRegistry()
    registry.add_provider("paidco", "Paid", base_url="https://paid.invalid/v1",
                          api_key_env="PAID_API_KEY", billing_type="paid", allow_paid=True)
    registry.add_model("paidco", "big")
    config = llm_router.load_config()
    config["paid_roles"] = ["planner"]
    config["roles"]["planner"].append({"provider": "paidco", "model": "big"})
    llm_router.save_config(config)

    team = _orchestrator()
    subprocess.run(["git", "init", "-q", str(tmp_path / "p")], check=True)
    tried = []

    class FakeRouter:
        def __init__(self, config):
            self.route = config["roles"]["planner"][0]

        def generate(self, *_args, **_kwargs):
            tried.append(self.route["provider"])
            if self.route["provider"] == "openrouter":
                raise RouterRateLimitError("openrouter", model="openrouter/free")
            return SimpleNamespace(text="ok", provider="paidco", model="big", total_tokens=1,
                                   attempts=1, tool_calls=())

    monkeypatch.setattr(llm_router, "ModelRouter", FakeRouter)
    call = lambda: team._router_generate(tmp_path / "p", "planner", "prompt", "system", 100)  # noqa: E731
    if consent == "1":
        call()
        assert tried == ["openrouter", "paidco"]
    else:
        with pytest.raises(team.RouterPausedError):
            call()
        assert tried == ["openrouter"]


def test_background_processes_never_inherit_paid_consent(monkeypatch, tmp_path):
    monkeypatch.setenv("AI_TEAM_ALLOW_PAID", "1")
    seen = {}

    class Started:
        pid = os.getpid()

        def __init__(self, _command, **kwargs):
            seen[len(seen)] = kwargs["env"]["AI_TEAM_ALLOW_PAID"]

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(subprocess, "Popen", Started)
    supervisor.DefaultLauncher().start(tmp_path, "dispatcher", tmp_path / "a.log")
    dispatcher.Dispatcher(tmp_path)._default_runner(["status"], 5.0)
    assert set(seen.values()) == {"0"} and len(seen) == 2


# -- recovery -----------------------------------------------------------------

def _wait(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return bool(predicate())


def _parent_with_child(tmp_path: Path) -> tuple[str, Path]:
    child_file = tmp_path / "child.pid"
    return (
        "import pathlib, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        f"target = pathlib.Path({str(child_file)!r})\n"
        "target.with_suffix('.tmp').write_text(str(child.pid))\n"
        "target.with_suffix('.tmp').rename(target)\n"
        "time.sleep(120)\n"), child_file


def test_stage_timeout_stops_the_whole_process_tree(monkeypatch, tmp_path):
    source, child_file = _parent_with_child(tmp_path)
    script = tmp_path / "orchestrator.py"
    script.write_text(source)
    monkeypatch.setattr(dispatcher, "ORCHESTRATOR_PATH", script)
    code = dispatcher.Dispatcher(tmp_path)._default_runner(["run"], 2.0)
    assert code == 124
    assert not pid_is_alive(int(child_file.read_text())), "Codex would keep writing"


def test_stop_reaps_children_of_a_component_from_an_older_supervisor(tmp_path):
    source, child_file = _parent_with_child(tmp_path)
    leader = subprocess.Popen([sys.executable, "-c", source], start_new_session=True)
    try:
        assert _wait(child_file.exists)
        supervisor.DefaultLauncher().terminate(leader.pid, pid_identity(leader.pid), grace=2.0)
        leader.wait(timeout=5)
        assert _wait(lambda: not pid_is_alive(int(child_file.read_text())))
    finally:
        try:
            os.killpg(leader.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _isolated_running_task(tmp_path: Path) -> tuple[Path, TaskStore, dict, Path]:
    team = _orchestrator()
    root = tmp_path / "project"
    root.mkdir()
    (root / "note.txt").write_text("start\n")
    for command in (["init", "-q"], ["add", "-A"],
                    ["-c", "user.name=t", "-c", "user.email=t@example.invalid",
                     "commit", "-qm", "base"]):
        subprocess.run(["git", *command], cwd=root, check=True)
    store = TaskStore(root)
    item = store.create("t", "r", [], baseline_hashes={}, isolate=True, auto_pipeline=True)
    item.update(status="planned", plan="Правка.\n\n## Разрешённые к изменению файлы\n- `note.txt`\n")
    store.save(item)
    item = store.load(item["id"])
    item = team.prepare_task_worktree(root, store, item)
    item.update(status="executing", active_stage="execute")
    store.save(item)
    workspace = Path(item["worktree"]["path"])
    (workspace / "note.txt").write_text("partial\n")
    return root, store, store.load(item["id"]), workspace


def test_isolated_task_recovery_snapshots_its_worktree(tmp_path):
    root, _store, item, _workspace = _isolated_running_task(tmp_path)
    state, recovered = dispatcher.Dispatcher(root)._handle_active_stage(item)
    assert state == "ready" and recovered["status"] == "interrupted"
    assert recovered["recovery_paths"] == ["note.txt"]


def test_unverified_worktree_is_left_alone_and_reported(tmp_path, monkeypatch):
    root, store, item, workspace = _isolated_running_task(tmp_path)
    subprocess.run(["git", "worktree", "remove", "--force", str(workspace)], cwd=root, check=True)
    flagged = []
    worker = dispatcher.Dispatcher(root)
    monkeypatch.setattr(worker, "_flag_intervention", lambda _item, reason: flagged.append(reason))
    assert worker._handle_active_stage(item)[0] == "busy"
    assert flagged == ["worktree"]
    assert store.load(item["id"])["status"] == "executing"


def test_cancelled_task_cannot_be_resumed(tmp_path):
    team = _orchestrator()
    root = tmp_path / "project"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    store = TaskStore(root)
    item = store.create("t", "r", [])
    item.update(status="cancelled", pause_requested=True)
    store.save(item)
    with pytest.raises(RuntimeError, match="отменена"):
        team.resume_task(SimpleNamespace(root=str(root), id=item["id"], codex_bin="x", timeout=1))


# -- Android ------------------------------------------------------------------

def test_boot_hooks_do_not_depend_on_the_script_shebang(tmp_path):
    """Android has no /usr/bin/env; Termux:Boot may start without termux-exec."""
    from ai_team import service
    boot_dir = tmp_path / "boot"
    service.install_autostart(tmp_path, boot_dir)
    for text in ((boot_dir / "ai-team-service").read_text(),
                 (ROOT / "scripts/termux/boot/50-ai-team.sh").read_text()):
        launch = next(line for line in text.splitlines() if line.rstrip().endswith("start"))
        assert 'sh "$AI_TEAM_ROOT/scripts/ai-team-service"' in launch
