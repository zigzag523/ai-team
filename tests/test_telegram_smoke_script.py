"""Offline tests for scripts/telegram_smoke_test.py (opt-in, docs/TELEGRAM_SMOKE_TEST.md).

Hard network guard: every test replaces socket.socket/create_connection so ANY
attempt to open a network connection raises AssertionError immediately. Live
``run_live`` logic is tested only with a fake ``subprocess.Popen`` double.
"""
from __future__ import annotations

import importlib.util
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

TEAM_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = TEAM_ROOT / "scripts" / "telegram_smoke_test.py"


def load_smoke_module():
    spec = importlib.util.spec_from_file_location("tg_smoke_script_test", SCRIPT_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["tg_smoke_script_test"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def _forbid_network(monkeypatch):
    def deny(*args, **kwargs):
        raise AssertionError("Outbound network connection is forbidden in telegram smoke tests!")
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    monkeypatch.setattr(socket, "create_connection", deny)


@pytest.fixture()
def smoke():
    return load_smoke_module()


def _fake_token() -> str:
    # Syntactically valid by BOT_TOKEN_RE (^\d{6,}:[A-Za-z0-9_-]{20,}$), never a real bot token:
    return "987654321:" + "Z" * 35



@pytest.fixture()
def forbid_run_live(smoke, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("run_live (controller start) must NOT be called in this test")
    monkeypatch.setattr(smoke, "run_live", boom)

def _setup_valid_gates(smoke, tmp_path, monkeypatch):
    cfg_dir = tmp_path / "smoke-config"
    st_dir = tmp_path / "smoke-state"
    cfg_dir.mkdir(mode=0o700)
    st_dir.mkdir(mode=0o700)
    os.chmod(cfg_dir, 0o700)
    os.chmod(st_dir, 0o700)
    proj = tmp_path / "disposable-project"
    proj.mkdir()
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)
    subprocess.run(["git", "init", "-q", str(proj)], check=True, env={"PATH": "/usr/bin:/bin"})

    tg_cfg = cfg_dir / "ai-team"
    tg_cfg.mkdir(mode=0o700)
    os.chmod(tg_cfg, 0o700)
    cfg_file = tg_cfg / "telegram-controller.json"
    cfg_file.write_text(json.dumps({
        "schema_version": 1,
        "bot_token": _fake_token(),
        "owner_telegram_id": 424242,
    }), encoding="utf-8")
    os.chmod(cfg_file, 0o600)

    env = {
        smoke.ACK_ENV: smoke.ACK_VALUE,
        "XDG_CONFIG_HOME": str(cfg_dir),
        "XDG_STATE_HOME": str(st_dir),
    }
    return env, proj, cfg_file, tg_cfg


def test_default_and_preflight_modes_never_start_processes(smoke, tmp_path, monkeypatch, capsys):
    env, proj, _, _ = _setup_valid_gates(smoke, tmp_path, monkeypatch)

    monkeypatch.setattr(smoke, "run_live", lambda *a, **k: pytest.fail("run_live called without --run"))
    monkeypatch.setattr(os, "environ", dict(os.environ) | env)
    assert smoke.main(["--project-root", str(proj)]) == 0
    assert smoke.main(["--preflight", "--project-root", str(proj)]) == 0
    out = capsys.readouterr().out
    assert "Живой прогон не запущен" in out
    assert "9. Сообщение со второго" in out or "9." in out


def test_run_refused_without_exact_ack_and_zero_popen(smoke, tmp_path, monkeypatch, capsys):
    env, proj, _, _ = _setup_valid_gates(smoke, tmp_path, monkeypatch)
    monkeypatch.setattr(os, "environ", dict(os.environ) | env)


    for bad_ack in (None, "", "1", "yes", smoke.ACK_VALUE.lower(), smoke.ACK_VALUE + " "):
        cur = dict(os.environ)
        if bad_ack is None:
            cur.pop(smoke.ACK_ENV, None)
        else:
            cur[smoke.ACK_ENV] = bad_ack
        monkeypatch.setattr(os, "environ", cur)
        rc = smoke.main(["--run", "--project-root", str(proj)])
        assert rc == 2, f"bad_ack={bad_ack!r} must exit 2"
    assert "ОТКАЗ" in capsys.readouterr().err


@pytest.mark.parametrize("bad_target", ["config_real", "state_real", "config_symlink", "state_home", "xdg_missing"])
def test_run_refused_on_production_or_symlink_xdg(smoke, tmp_path, monkeypatch, bad_target):
    env, proj, _, _ = _setup_valid_gates(smoke, tmp_path, monkeypatch)
    cur = dict(os.environ) | env
    if bad_target == "config_real":
        cur["XDG_CONFIG_HOME"] = str(Path.home() / ".config")
    elif bad_target == "state_real":
        cur["XDG_STATE_HOME"] = str(Path.home() / ".local" / "state")
    elif bad_target == "state_home":
        cur["XDG_STATE_HOME"] = str(Path.home())
    elif bad_target == "config_symlink":
        link = tmp_path / "cfg-link"
        os.symlink(cur["XDG_CONFIG_HOME"], link)
        cur["XDG_CONFIG_HOME"] = str(link)
    elif bad_target == "xdg_missing":
        cur.pop("XDG_CONFIG_HOME", None)
        cur.pop("XDG_STATE_HOME", None)
    monkeypatch.setattr(os, "environ", cur)
    
    assert smoke.main(["--run", "--project-root", str(proj)]) == 2


@pytest.mark.parametrize("kind", ["ai_team_repo", "non_git", "git_subdir"])
def test_run_refused_on_non_disposable_project(smoke, tmp_path, monkeypatch, kind):
    env, _, _, _ = _setup_valid_gates(smoke, tmp_path, monkeypatch)
    monkeypatch.setattr(os, "environ", dict(os.environ) | env)
    if kind == "ai_team_repo":
        target = str(TEAM_ROOT)
    elif kind == "non_git":
        d = tmp_path / "plain-dir"
        d.mkdir()
        target = str(d)
    else:
        sub = Path(tmp_path) / "disposable-project" / "subdir"
        sub.mkdir(parents=True, exist_ok=True)
        target = str(sub)
    
    assert smoke.main(["--run", "--project-root", target]) == 2


@pytest.mark.parametrize("kind", ["chmod_644", "symlink_cfg", "missing_cfg", "bad_token", "bool_owner"])
def test_run_refused_on_bad_bot_config(smoke, tmp_path, monkeypatch, kind):
    env, proj, cfg_file, _ = _setup_valid_gates(smoke, tmp_path, monkeypatch)
    monkeypatch.setattr(os, "environ", dict(os.environ) | env)
    if kind == "chmod_644":
        os.chmod(cfg_file, 0o644)
    elif kind == "symlink_cfg":
        real_other = cfg_file.parent / "other.json"
        real_other.write_text(cfg_file.read_text(encoding="utf-8"), encoding="utf-8")
        os.chmod(real_other, 0o600)
        cfg_file.unlink()
        os.symlink(str(real_other), str(cfg_file))
    elif kind == "missing_cfg":
        cfg_file.unlink()
    elif kind == "bad_token":
        cfg_file.write_text(json.dumps({"schema_version": 1, "bot_token": "not-a-token-12345678901234567890", "owner_telegram_id": 1}), encoding="utf-8")
        os.chmod(cfg_file, 0o600)
    elif kind == "bool_owner":
        cfg_file.write_text(json.dumps({"schema_version": 1, "bot_token": _fake_token(), "owner_telegram_id": True}), encoding="utf-8")
        os.chmod(cfg_file, 0o600)
    
    assert smoke.main(["--run", "--project-root", str(proj)]) == 2


@pytest.mark.parametrize("policy_payload", [
    {"schema_version": 1, "router_free_routes": {}, "router_paid_routes": {}},
    {"schema_version": 1, "router_free_routes": {}, "allow_paid": True},
    {"schema_version": 1, "router_free_routes": {"planner": [{"provider": "tookenclub", "model": "paid-x"}]}},
    {"schema_version": 1, "router_free_routes": {"planner": [{"provider": "openrouter", "model": "openai/gpt-paid"}]}},
])
def test_run_refused_on_paid_policy(smoke, tmp_path, monkeypatch, policy_payload):
    env, proj, _, cfg_dir_ai = _setup_valid_gates(smoke, tmp_path, monkeypatch)
    monkeypatch.setattr(os, "environ", dict(os.environ) | env)
    pol = cfg_dir_ai / "ai-team-policy.json"
    pol.write_text(json.dumps(policy_payload), encoding="utf-8")
    
    assert smoke.main(["--run", "--project-root", str(proj)]) == 2


@pytest.mark.parametrize("bad_dur", [float("nan"), float("inf"), float("-inf"), 0, -1, 5, 999999, True])
def test_duration_bounds_rejected_even_with_run(smoke, tmp_path, monkeypatch, bad_dur):
    env, proj, _, _ = _setup_valid_gates(smoke, tmp_path, monkeypatch)
    monkeypatch.setattr(os, "environ", dict(os.environ) | env)
    
    try:
        rc = smoke.main(["--run", "--project-root", str(proj), "--duration", str(bad_dur)])
    except SystemExit as exc:  # argparse rejects non-numeric strings (e.g. 'True') with code 2
        rc = exc.code
    assert rc == 2


def test_missing_free_policy_is_allowed_and_uses_fail_closed_zero_routes(smoke, tmp_path, monkeypatch, capsys):
    env, proj, _, _ = _setup_valid_gates(smoke, tmp_path, monkeypatch)
    monkeypatch.setattr(os, "environ", dict(os.environ) | env)
    
    assert smoke.main(["--preflight", "--project-root", str(proj)]) == 0
    out = capsys.readouterr().out
    assert "бесплатных маршрутов по ролям" in out


class _FakeProc:
    def __init__(self, rc=0, out="", err="", raise_timeout=True):
        self._rc = rc
        self._out = out
        self._err = err
        self.returncode = rc
        self._raise_timeout = raise_timeout
        self.signals = []

    def communicate(self, timeout=None):
        if self._raise_timeout and timeout and timeout > 10:
            raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout)
        return self._out, self._err

    def poll(self):
        return self.returncode if self._rc else None

    def send_signal(self, sig):
        self.signals.append(sig)

    def terminate(self):
        self.returncode = -15

    def kill(self):
        self.returncode = -9


def test_live_run_uses_install_code_for_root_and_redacts_token_on_crash(smoke, tmp_path, monkeypatch, capsys):
    env, proj, _, _ = _setup_valid_gates(smoke, tmp_path, monkeypatch)
    monkeypatch.setattr(os, "environ", dict(os.environ) | env)
    token = _fake_token()
    captured = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return _FakeProc(rc=3, out="started\n", err=f"boom https://api.telegram.org/bot{token}/getUpdates failed\n", raise_timeout=False)

    # First verify main() gates pass without running live, then exercise run_live with the process fake:
    real_run_live = smoke.run_live
    monkeypatch.setattr(smoke, "run_live", lambda *a, **k: 0)
    assert smoke.main(["--run", "--project-root", str(proj), "--duration", "60"]) == 0
    monkeypatch.setattr(smoke, "run_live", real_run_live)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    rc = real_run_live(60.0, proj.resolve())
    assert rc == 1, "crashed controller (non-zero exit) must report smoke NOT passed"
    cmd = captured["cmd"]
    assert Path(cmd[1]).resolve() == (TEAM_ROOT / "ai_team" / "telegram_controller.py").resolve()
    assert "--root" in cmd and cmd[cmd.index("--root") + 1] == str(proj.resolve())
    assert captured["kwargs"]["cwd"] == str(proj.resolve())
    py_path = captured["kwargs"]["env"]["PYTHONPATH"]
    assert py_path.split(os.pathsep)[0] == str(TEAM_ROOT)
    err_out = capsys.readouterr().err
    assert token not in err_out, "bot token must never appear in diagnostic output!"


def test_smoke_script_has_real_world_refusal_via_subprocess(smoke, tmp_path):
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / "c"),
        "XDG_STATE_HOME": str(tmp_path / "s"),
    }
    (tmp_path / "c").mkdir()
    (tmp_path / "s").mkdir()
    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--run", "--project-root", str(tmp_path)],
        env=env, capture_output=True, text=True, timeout=30, cwd=str(tmp_path),
    )
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "ОТКАЗ" in proc.stderr
