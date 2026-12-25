"""Real startup path: CLI -> Supervisor -> Dispatcher -> Router -> Codex.

Everything runs as real processes in a private HOME. Only the two external
services are replaced: the model provider by a local HTTP server registered
through the normal ``add-provider`` command, and Codex by a small executable
speaking the same app-server/exec protocol. Nothing leaves the machine.
"""
from __future__ import annotations

import http.server
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SERVICE = ROOT / "scripts" / "ai-team-service"
ORCHESTRATOR = ROOT / "scripts" / "ai-team"

PLAN = """Добавить строку в note.txt.

## Разрешённые к изменению файлы
- `note.txt`
"""

PATCH = """diff --git a/note.txt b/note.txt
--- a/note.txt
+++ b/note.txt
@@ -1 +1 @@
-start
+patched
"""

FAKE_CODEX = r'''#!{python}
import json, os, pathlib, sys, time
base = pathlib.Path({base!r})
if sys.argv[1] == "app-server":
    used = 95 if (base / "quota-exhausted").exists() else 5
    answers = {{
        "initialize": {{}},
        "account/read": {{"account": {{"type": "chatgpt"}}}},
        "config/read": {{"config": {{"model_provider": "openai", "openai_base_url": None,
                        "chatgpt_base_url": {endpoint!r}}}}},
        "account/gatewayOAuth/read": {{"providerId": "openai", "required": False}},
        "account/rateLimits/read": {{"rateLimits": {{"primary": {{
            "usedPercent": used, "windowDurationMins": 300,
            "resetsAt": int(time.time()) + 2}}}}}},
    }}
    for line in sys.stdin:
        message = json.loads(line)
        if "id" in message:
            print(json.dumps({{"id": message["id"], "result": answers[message["method"]]}}), flush=True)
    raise SystemExit
target = pathlib.Path(sys.argv[sys.argv.index("--cd") + 1]) / "note.txt"
sys.stdin.read()
with (base / "codex-runs").open("a") as log:
    log.write(str(os.getpid()) + "\n")
target.write_text("done by codex\n")
while (base / "codex-hang").exists():
    time.sleep(0.05)
print("Готово: note.txt обновлён.")
'''


class Provider(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        prompt = json.dumps(body, ensure_ascii=False)
        self.server.calls += 1
        if self.server.rate_limited > 0:
            self.server.rate_limited -= 1
            payload = json.dumps({"error": {"message": "rate limit"}}).encode()
            self.send_response(429)
            self.send_header("Retry-After", "1")
        else:
            text = "VERDICT: APPROVE" if "APPROVE" in prompt else PLAN
            if "unified diff" in prompt:
                text = PATCH
            payload = json.dumps({"id": "x", "choices": [{
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": text}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10}}).encode()
            self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class Phone:
    """A clean device: private HOME, a target Git project, fake services."""

    def __init__(self, base: Path):
        self.base = base
        self.home = base / "home"
        self.project = base / "project"
        for path in (self.home, self.project, base / "bin", base / "ctl"):
            path.mkdir(parents=True)
        from ai_team.codex_usage import CHATGPT_DEFAULT_BASE_URL
        codex = base / "bin" / "codex"
        codex.write_text(FAKE_CODEX.format(python=sys.executable, base=str(base / "ctl"),
                                           endpoint=CHATGPT_DEFAULT_BASE_URL))
        codex.chmod(0o755)
        self.env = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("XDG_", "AI_TEAM_")) and not key.endswith("_API_KEY")
        }
        self.env.update(
            HOME=str(self.home), PYTHON=sys.executable, PYTHONDONTWRITEBYTECODE="1",
            PATH=f"{base / 'bin'}{os.pathsep}{os.environ['PATH']}",
            AI_TEAM_PROJECT_ROOT=str(self.project), GIT_CONFIG_GLOBAL=os.devnull,
        )
        (self.project / "note.txt").write_text("start\n")
        for command in (["init", "-q"], ["add", "-A"],
                        ["-c", "user.name=t", "-c", "user.email=t@example.invalid",
                         "commit", "-qm", "base"]):
            subprocess.run(["git", *command], cwd=self.project, check=True, env=self.env)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        self.server.calls = self.server.rate_limited = 0
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def flag(self, name: str) -> Path:
        return self.base / "ctl" / name

    def run(self, *command, ok=(0,), timeout=60) -> str:
        result = subprocess.run([str(part) for part in command], cwd=self.project, env=self.env,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                timeout=timeout)
        output = result.stdout + result.stderr
        assert result.returncode in ok, f"{command} -> {result.returncode}\n{output}"
        return output

    def service(self, *args, ok=(0,)) -> str:
        return self.run("sh", SERVICE, *args, ok=ok)

    def router(self, *args, ok=(0,)) -> str:
        return self.run(sys.executable, ROOT / "llm_router.py", *args, ok=ok)

    def configure(self) -> None:
        config = self.home / ".config" / "ai-team"
        config.mkdir(parents=True, exist_ok=True)
        (config / ".env").write_text("LOCALFREE_API_KEY=test-only-value\n")
        self.router("add-provider", "--id", "localfree", "--label", "Local free",
                    "--base-url", f"http://127.0.0.1:{self.server.server_port}/v1",
                    "--api-key-env", "LOCALFREE_API_KEY", "--billing-type", "free")
        self.router("add-model", "--provider", "localfree", "--model", "m1",
                    "--capabilities", "chat")
        self.router("setup-free")

    def tasks(self) -> list[dict]:
        found = []
        state = self.home / ".local" / "state" / "ai-team"
        for path in state.rglob("*.json"):
            try:
                value = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if isinstance(value, dict) and "request" in value and "status" in value:
                found.append(value)
        return found

    def wait_task(self, predicate, timeout=60) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for item in self.tasks():
                if predicate(item):
                    return item
            time.sleep(0.2)
        logs = "\n".join(path.read_text(errors="replace")[-3000:]
                         for path in self.home.rglob("*.log"))
        raise AssertionError(f"tasks={[(t['status'], t.get('error')) for t in self.tasks()]}\n{logs}")

    def limit_window_passed(self) -> None:
        """Stand-in for waiting out the 60-second minimum provider cooldown."""
        for path in self.home.rglob("*cooldown*.json"):
            path.unlink()

    def component_pid(self, name: str) -> int:
        state = next((self.home / ".local/state/ai-team/supervisor").glob("*/state.json"))
        return json.loads(state.read_text())["components"][name]["pid"]

    def close(self) -> None:
        for name in ("codex-hang", "quota-exhausted"):
            self.flag(name).unlink(missing_ok=True)
        self.service("stop", ok=(0, 1))
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def phone(tmp_path):
    device = Phone(tmp_path)
    yield device
    device.close()


def _complete(item: dict) -> bool:
    return item["status"] == "reviewed" and item.get("auto_pipeline_complete") is True


def test_first_start_reports_missing_routes_then_becomes_ready(phone):
    output = phone.service("up", ok=(3,))
    assert "ЗАПУЩЕНО, НО НЕ НАСТРОЕНО" in output and "setup-free" in output
    # No Telegram settings: no crash loop and no false alarm.
    assert "Статус: здоров." in phone.service("status")
    phone.configure()
    assert "ГОТОВО" in phone.service("up")
    phone.service("restart")
    assert "ГОТОВО" in phone.service("up")
    assert "stopped" in phone.service("stop")
    assert phone.server.calls == 0


def test_rate_limited_task_pauses_then_dispatcher_finishes_it(phone):
    phone.configure()
    phone.server.rate_limited = 1
    phone.run("sh", ORCHESTRATOR, "run", "Обнови note.txt", ok=(1, 2))
    paused = phone.wait_task(lambda item: item["status"] == "router_paused", timeout=2)
    assert paused["pause_stage"] == "plan"
    assert "[ПАУЗА]" in phone.service("up")
    phone.service("stop")
    phone.limit_window_passed()
    phone.service("up")
    done = phone.wait_task(_complete)
    assert done["id"] == paused["id"]
    # The owner's checkout is untouched; the result is in the task worktree.
    assert (phone.project / "note.txt").read_text() == "start\n"
    assert (Path(done["worktree"]["path"]) / "note.txt").read_text() == "done by codex\n"


def test_exhausted_codex_quota_pauses_and_resumes(phone):
    phone.configure()
    phone.flag("quota-exhausted").touch()
    phone.run("sh", ORCHESTRATOR, "run", "Обнови note.txt", ok=(1, 2))
    phone.wait_task(lambda item: item["status"] == "quota_paused", timeout=2)
    assert not phone.flag("codex-runs").exists()
    phone.flag("quota-exhausted").unlink()
    phone.service("up")
    phone.wait_task(_complete)
    assert len(phone.flag("codex-runs").read_text().split()) == 1


def test_killed_dispatcher_leaves_no_writer_and_task_recovers(phone):
    phone.configure()
    phone.server.rate_limited = 1
    phone.run("sh", ORCHESTRATOR, "run", "Обнови note.txt", ok=(1, 2))
    phone.flag("codex-hang").touch()
    phone.limit_window_passed()
    phone.service("up")
    phone.wait_task(lambda item: item["status"] == "executing" and phone.flag("codex-runs").exists())
    codex_pid = int(phone.flag("codex-runs").read_text().split()[0])
    os.kill(phone.component_pid("dispatcher"), signal.SIGKILL)
    from ai_team.supervision import pid_is_alive
    deadline = time.monotonic() + 20
    while pid_is_alive(codex_pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not pid_is_alive(codex_pid), "Codex kept writing after its dispatcher died"
    phone.flag("codex-hang").unlink()
    phone.wait_task(_complete, timeout=90)
    assert len(phone.flag("codex-runs").read_text().split()) == 2


def test_without_codex_a_free_model_patch_is_checked_then_applied(phone):
    phone.configure()
    (phone.base / "bin" / "codex").unlink()
    task = phone.base / "task.md"
    task.write_text("Обнови note.txt")
    phone.run("sh", ORCHESTRATOR, "plan", "--title", "Правка", "--task-file", task)
    task_id = phone.tasks()[0]["id"]
    phone.run("sh", ORCHESTRATOR, "router-patch", task_id)
    assert (phone.project / "note.txt").read_text() == "start\n"
    phone.run("sh", ORCHESTRATOR, "apply-router-patch", task_id)
    assert (phone.project / "note.txt").read_text() == "patched\n"
