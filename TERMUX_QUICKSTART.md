# AI TEAM on Termux: quick start

AI TEAM needs no Python packages. Its state is plain JSON files, not SQLite, so there is no database to create or migrate.

## Update and start (AI TEAM already installed)

Copy the whole block. It keeps your keys, settings and tasks: they live in `~/.config/ai-team` and `~/.local/state/ai-team`, outside the repository.

```sh
cd ~/ai-team && \
sh scripts/ai-team-service stop && \
git fetch origin && \
git switch fix/termux-launch-readiness && \
git pull --ff-only && \
{ python llm_router.py setup-free; sh scripts/ai-team-service up; }
```

You are ready when the last line is `ГОТОВО: AI TEAM работает.`

If `git switch` refuses because of local changes, run `git status --short` and commit or `git stash` them. Nothing is overwritten.

After the pull request is merged, use `git switch main` in place of `git switch fix/termux-launch-readiness`.

**You manage another project, not `~/ai-team`?** Put it in front of `stop` and `up`: `sh scripts/ai-team-service --project-root ~/my-project up`. The service handles tasks of that one project only.

## First installation

You need Termux from F-Droid or GitHub, internet access and about 200 MB free.

```sh
pkg install git -y && \
git clone --branch fix/termux-launch-readiness https://github.com/zigzag523/ai-team.git ~/ai-team && \
sh ~/ai-team/scripts/termux/setup.sh
```

`setup.sh` installs `python`, `git` and `gh`, creates the private folders and starts the service. It is safe to run again. Python 3.11 or newer is required.

## Free provider keys

One key is enough. More keys give more fallback when a limit runs out. The key is typed hidden, and `setup-free` then gives every role its free routes:

```sh
cd ~/ai-team
python llm_router.py setup-free --key openrouter
python llm_router.py setup-free --key gemini
python llm_router.py setup-free --key groq
sh scripts/ai-team-service restart
```

| Provider | Get a key | Cost |
| --- | --- | --- |
| OpenRouter | openrouter.ai/keys | `openrouter/free` always costs zero |
| Gemini | aistudio.google.com/apikey | free unless billing is enabled on that Google project |
| Groq | console.groq.com/keys | free unless you upgrade the account to a paid plan |

- `setup-free` never removes your routes and never adds a paid one. With everything already set up, it changes nothing.
- Keys are stored in `~/.config/ai-team/.env`. To replace one, edit it with `nano ~/.config/ai-team/.env`, then run `restart`.
- A paid provider is used only when you approved the provider and the role **and** start that one command with `AI_TEAM_ALLOW_PAID=1`. The background service never uses paid routes.

## Give it work

Run tasks from inside a Git project that has at least one commit and no uncommitted changes. Start the service for that same project.

```sh
cd ~/my-project
sh ~/ai-team/scripts/ai-team-service up
sh ~/ai-team/scripts/ai-team run "Describe the task here"
sh ~/ai-team/scripts/ai-team status
sh ~/ai-team/scripts/ai-team show TASK_ID
```

`run` plans, writes the change, reviews it, and leaves the result in a separate worktree. Your own files stay as they were. `git worktree list` shows where the result is.

**The writing step needs the Codex CLI, signed in with ChatGPT.** Check with `codex --version`. OpenAI does not support Codex on Termux officially, so AI TEAM does not install it. Without it `run` stops at that step with `Не найден Codex CLI`; once Codex works, continue with `ai-team retry TASK_ID`.

Without Codex, a free model can propose a change that you check and apply yourself. This edits the project files directly:

```sh
echo "Describe the task here" > ~/task.md
sh ~/ai-team/scripts/ai-team plan --title "My task" --task-file ~/task.md
sh ~/ai-team/scripts/ai-team router-patch TASK_ID
sh ~/ai-team/scripts/ai-team show TASK_ID
sh ~/ai-team/scripts/ai-team apply-router-patch TASK_ID
```

## Check, logs, stop, resume

Run these from the project folder, or add `--project-root`.

```sh
sh ~/ai-team/scripts/ai-team-service status            # last line: "Статус: здоров."
sh ~/ai-team/scripts/ai-team-service doctor            # full local check, no network
sh ~/ai-team/scripts/ai-team-service logs --lines 80
sh ~/ai-team/scripts/ai-team-service stop
sh ~/ai-team/scripts/ai-team-service up                # start again and resume
```

`up` exit codes: `0` ready, `1` a process did not stay up, `3` running but no free route is set up.

Stopping is safe at any moment. Unfinished tasks are saved; after `up` they continue by themselves:

- `router_paused` waits for the free provider limit. The shortest wait is 60 seconds, and repeated limits wait longer.
- `quota_paused` waits for the Codex quota.
- `interrupted` continues after a check that nobody changed the files meanwhile.

To continue one task by hand: `sh ~/ai-team/scripts/ai-team resume TASK_ID`.

## Common problems

| You see | Do this |
| --- | --- |
| `НЕТ МАРШРУТА` or `ЗАПУЩЕНО, НО НЕ НАСТРОЕНО` | `python ~/ai-team/llm_router.py setup-free --key openrouter`, then `restart` |
| `[ПАУЗА] Бесплатный лимит временно исчерпан` | Nothing. Tasks continue after the pause |
| Router error `HTTP 401` or `403` | The key is wrong: fix `~/.config/ai-team/.env`, then `restart` |
| `Не удалось прочитать AI Team policy` | `python ~/ai-team/llm_router.py policy-repair`. If it also fails, the JSON in `~/.config/ai-team/ai-team-policy.json` is damaged: rename that file and run `setup-free` |
| `[ВНИМАНИЕ] Telegram не запущен` | `python ~/ai-team/scripts/configure_telegram.py`. Telegram is optional |
| `Рабочее ... состояние изменилось` | Files changed while a task was paused. Check `git status`, then create a new task |
| Service disappears when the screen is off | Run `termux-wake-lock` and set Android battery use for Termux to unrestricted. `up` picks the tasks up again |

Provider errors in detail: `python ~/ai-team/llm_router.py errors`.
