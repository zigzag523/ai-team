import subprocess
from unittest.mock import patch
import pytest
from ai_team.analysis_context import analysis_request, source_evidence
from ai_team import telegram_controller as tg


def test_evidence_is_static_and_bounded(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "app.py").write_text('def start():\n    launch("private value")\n')
    (tmp_path / "secret.py").write_text("hidden()")
    (tmp_path / "link.py").symlink_to("secret.py")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    assert source_evidence(tmp_path, "app.py", lambda p: p == "secret.py") == "app.py: 2 launch()"


def test_mode():
    assert analysis_request("Исследуй структуру проекта и составь краткий отчёт о его архитектуре. Файлы не изменяй.")
    assert analysis_request("Объясни код")
    assert not analysis_request("Изучи код и исправь тесты")
    assert not analysis_request("Добавь модуль")


def test_report(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    api = tg.TelegramAPI("test")
    bot = tg.Controller(tmp_path, api, owner_id=12345)
    request = "Исследуй структуру проекта"
    item = dict(id="123456789a", request=request, analysis_only=True, status="planned",
                plan="Отчёт\n" * 1000 + "Конец отчёта")
    with patch.object(bot, "_require_agent"), patch.object(tg, "record_agent_result"), \
            patch.object(tg, "list_tasks", side_effect=[[], [item]]), \
            patch.object(tg, "_run_cli", return_value=(0, "План готов. ID задачи: 123456789a (источник: router)")) as cli, \
            patch.object(api, "_post", return_value={}) as post:
        assert bot._create_plan_sync(12345, request) == 0
        assert "--analysis-only" in cli.call_args.args
        method, data, mime, _ = post.call_args.args
        assert method == "sendDocument" and "multipart/form-data" in mime
        assert b"analysis-123456789a.md" in data and item["plan"].encode() in data
        assert "ask:exec" not in str(tg.task_keyboard(item))
        with patch.object(tg, "load_task", return_value=item):
            bot.handle_callback({"data": "report:123456789a"}, 12345)
        assert sum(c.args[0] == "sendDocument" for c in post.call_args_list) == 2
        with pytest.raises(RuntimeError):
            api.report(12345, dict(item, analysis_only=False))
