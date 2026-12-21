from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_team import github_host
from ai_team.github_host import GitHubHostError


def _completed(args, code=0, out="", err=""):
    return subprocess.CompletedProcess(args, code, out, err)


class GithubHostAuthTests(unittest.TestCase):
    def test_auth_status_parses_login_without_touching_tokens(self):
        seen: list[list[str]] = []

        def fake_run(args, **kwargs):
            seen.append(list(args))
            if args[:3] == ["gh", "auth", "status"]:
                return _completed(args, 0,
                                  "github.com\n  ✓ Logged in to github.com as some-user (GH_TOKEN)\n")
            raise AssertionError(args)

        with patch.object(github_host.shutil, "which", return_value="/usr/bin/gh"), \
                patch.object(github_host.subprocess, "run", side_effect=fake_run):
            status = github_host.auth_status()
        self.assertTrue(status["authorized"])
        self.assertEqual(status["login"], "some-user")
        # The module must never attempt to read or print a token.
        for args in seen:
            self.assertNotIn("auth token", " ".join(args))

    def test_auth_status_unauthorized(self):
        with patch.object(github_host.shutil, "which", return_value="/usr/bin/gh"), \
                patch.object(github_host.subprocess, "run",
                             return_value=_completed([], 1, "", "You are not logged into any GitHub hosts")):
            status = github_host.auth_status()
        self.assertFalse(status["authorized"])
        self.assertIsNone(status["login"])

    def test_auth_status_when_gh_missing(self):
        with patch.object(github_host.shutil, "which", return_value=None):
            status = github_host.auth_status()
        self.assertEqual(status, {"available": False, "authorized": False, "login": None})


class GithubHostRepoTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def _authorized(self):
        return patch.object(github_host, "auth_status",
                            return_value={"available": True, "authorized": True,
                                          "login": "u"})

    def test_list_repositories_parses_fields(self):
        payload = (
            '[{"nameWithOwner": "zigzag523/ai-team", "isPrivate": false,'
            ' "defaultBranchRef": {"name": "main"},'
            ' "url": "https://github.com/zigzag523/ai-team",'
            ' "pushedAt": "2026-12-19T00:00:00Z"}]'
        )
        with self._authorized(), \
                patch.object(github_host, "_run",
                             return_value=_completed([], 0, payload)):
            items = github_host.list_repositories()
        self.assertEqual(items[0]["slug"], "zigzag523/ai-team")
        self.assertEqual(items[0]["default_branch"], "main")
        self.assertFalse(items[0]["private"])

    def test_list_repositories_requires_auth(self):
        with patch.object(github_host, "auth_status",
                          return_value={"available": True, "authorized": False,
                                        "login": None}):
            with self.assertRaises(GitHubHostError):
                github_host.list_repositories()

    def test_clone_uses_argv_without_shell_and_refuses_existing_dest(self):
        dest = Path(self.temp.name) / "clone-target"
        calls = []

        def fake_run(args, **kwargs):
            calls.append({"args": list(args), **kwargs})
            return _completed(args, 0)

        with self._authorized(), \
                patch.object(github_host, "_run", side_effect=fake_run):
            github_host.clone_repository("zigzag523/ai-team", dest)
        self.assertEqual(calls[0]["args"][:3], ["gh", "repo", "clone"])
        self.assertNotIn("shell", calls[0])
        dest.mkdir(parents=True)
        with self._authorized():
            with self.assertRaises(GitHubHostError):
                github_host.clone_repository("zigzag523/ai-team", dest)

    def test_repository_state_reads_branch_and_dirty_files(self):
        repo = Path(self.temp.name) / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        outputs = {
            ("rev-parse", "--abbrev-ref", "HEAD"): "feature/x\n",
            ("status", "--porcelain"): " M ai_team/core.py\n?? new.txt\n",
            ("rev-list", "--count", "origin/feature/x..HEAD"): "2\n",
            ("rev-list", "--count", "HEAD..origin/feature/x"): "1\n",
            ("log", "-1", "--format=%h %s"): "abc1234 fix things\n",
        }

        def fake_run(args, **kwargs):
            key = tuple(args[3:])
            return _completed(args, 0, outputs.get(key, ""))

        with patch.object(github_host.subprocess, "run", side_effect=fake_run):
            state = github_host.repository_state(repo)
        self.assertEqual(state["branch"], "feature/x")
        self.assertEqual(state["dirty_count"], 2)
        self.assertEqual(state["ahead"], 2)
        self.assertEqual(state["behind"], 1)
        self.assertIn("abc1234", state["last_commit"])

    def test_repository_state_rejects_non_repo(self):
        plain = Path(self.temp.name) / "plain"
        plain.mkdir()
        with self.assertRaises(GitHubHostError):
            github_host.repository_state(plain)

    def test_open_pull_requests_parses_list(self):
        payload = ('[{"number": 12, "title": "Add feature",'
                   ' "headRefName": "feat", "url": "https://github.com/a/b/pull/12"}]')
        with self._authorized(), \
                patch.object(github_host, "_run",
                             return_value=_completed([], 0, payload)):
            pulls = github_host.open_pull_requests("a/b")
        self.assertEqual(pulls[0]["number"], 12)
        self.assertEqual(pulls[0]["url"], "https://github.com/a/b/pull/12")

    def test_gh_errors_are_truncated_and_do_not_leak_env(self):
        with self._authorized(), \
                patch.object(github_host, "_run",
                             return_value=_completed([], 1, "", "x" * 1000)):
            with self.assertRaises(GitHubHostError) as ctx:
                github_host.open_pull_requests("a/b")
        self.assertLessEqual(len(str(ctx.exception)), 420)




class GithubHostTokenTests(unittest.TestCase):
    def test_auth_status_parses_current_account_wording(self):
        output = "github.com\n  ✓ Logged in to github.com account zigzag523 (GH_TOKEN)\n"
        with patch.object(github_host.shutil, "which", return_value="/usr/bin/gh"), \
                patch.object(github_host, "_run",
                             return_value=_completed([], 0, output)):
            status = github_host.auth_status()
        self.assertTrue(status["authorized"])
        self.assertEqual(status["login"], "zigzag523")

    def test_save_api_token_validates_with_gh_token_environment_and_stores_private(self):
        import os
        import tempfile
        from pathlib import Path

        token = "github_pat_" + "A" * 40
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "config" / "ai-team" / "github-token"
            target.parent.mkdir(parents=True)
            target.write_text("old-invalid-token\\n", encoding="utf-8")
            os.chmod(target.parent, 0o700)
            os.chmod(target, 0o600)
            calls = []

            def fake_run(args, **kwargs):
                calls.append((list(args), dict(kwargs)))
                return _completed(args, 0, "zigzag523\n")

            with patch.dict(os.environ, {
                    "XDG_CONFIG_HOME": str(Path(directory) / "config"),
                    "XDG_STATE_HOME": str(Path(directory) / "state"),
                }), \
                    patch.object(github_host.shutil, "which", return_value="/usr/bin/gh"), \
                    patch.object(github_host.subprocess, "run", side_effect=fake_run):
                login = github_host.save_api_token(token)
                self.assertEqual(login, "zigzag523")
                self.assertTrue(github_host.has_api_token())
                self.assertEqual(github_host._load_stored_token(), token)
                self.assertEqual(target.stat().st_mode & 0o777, 0o600)
                self.assertEqual(target.parent.stat().st_mode & 0o777, 0o700)

            args, kwargs = calls[0]
            self.assertEqual(args, ["/usr/bin/gh", "api", "user", "--jq", ".login"])
            self.assertEqual(kwargs["env"]["GH_TOKEN"], token)
            self.assertNotIn(token, " ".join(args))

    def test_process_environment_uses_real_git_helper_without_exporting_pat(self):
        import os
        import shlex
        import subprocess
        import tempfile
        from pathlib import Path

        token = "ghp_" + "E" * 36
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config"
            secret_dir = config / "ai-team"
            secret_dir.mkdir(parents=True)
            token_file = secret_dir / "github-token"
            token_file.write_text(token + "\n", encoding="utf-8")
            os.chmod(secret_dir, 0o700)
            os.chmod(token_file, 0o600)
            state = Path(directory) / "state"
            with patch.dict(os.environ, {
                "XDG_CONFIG_HOME": str(config), "XDG_STATE_HOME": str(state),
                "GH_TOKEN": token, "GITHUB_TOKEN": token,
                "GH_ENTERPRISE_TOKEN": token, "GITHUB_ENTERPRISE_TOKEN": token,
                "GIT_CONFIG_COUNT": "0", "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
            }):
                env = github_host.process_environment()
            helper_config = env["GIT_CONFIG_VALUE_0"]
            self.assertTrue(helper_config.startswith("!"))
            helper = Path(shlex.split(helper_config[1:])[0])
            for name in (
                "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN",
                "GITHUB_ENTERPRISE_TOKEN",
            ):
                self.assertNotIn(name, env)
            self.assertEqual(env["GIT_CONFIG_COUNT"], "1")
            self.assertEqual(env["GIT_CONFIG_KEY_0"], "credential.helper")
            self.assertTrue(helper.is_file())
            self.assertEqual(helper.stat().st_mode & 0o777, 0o700)
            self.assertNotIn(token, helper.read_text(encoding="utf-8"))

            result = subprocess.run(
                ["git", "credential", "fill"],
                input="protocol=https\nhost=github.com\n\n",
                capture_output=True, text=True, env=env, check=True,
            )
            self.assertIn("username=x-access-token", result.stdout)
            self.assertIn("password=" + token, result.stdout)

    def test_git_credential_helper_emits_secret_only_for_github_get(self):
        import os
        import shlex
        import subprocess
        import tempfile
        from pathlib import Path

        token = "github_pat_" + "F" * 40
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config"
            secret_dir = config / "ai-team"
            secret_dir.mkdir(parents=True)
            token_file = secret_dir / "github-token"
            token_file.write_text(token + "\n", encoding="utf-8")
            os.chmod(secret_dir, 0o700)
            os.chmod(token_file, 0o600)
            with patch.dict(os.environ, {
                "XDG_CONFIG_HOME": str(config),
                "XDG_STATE_HOME": str(Path(directory) / "state"),
                "GH_TOKEN": "",
                "GIT_CONFIG_COUNT": "0",
            }):
                env = github_host.process_environment()
                helper_config = env["GIT_CONFIG_VALUE_0"]
                self.assertTrue(helper_config.startswith("!"))
                helper = shlex.split(helper_config[1:])[0]
                # "!" is Git's shell-helper prefix, not part of the executable path.
                result = subprocess.run(
                    [helper, "get"],
                    input="protocol=https\nhost=github.com\n\n",
                    capture_output=True, text=True, check=True,
                )
                other = subprocess.run(
                    [helper, "get"],
                    input="protocol=https\nhost=example.com\n\n",
                    capture_output=True, text=True, check=True,
                )
            self.assertEqual(
                result.stdout,
                "username=x-access-token\npassword=" + token + "\n\n",
            )
            self.assertEqual(other.stdout, "")

    def test_invalid_token_is_rejected_before_any_process(self):
        with patch.object(github_host.shutil, "which", return_value="/usr/bin/gh"), \
                patch.object(github_host.subprocess, "run") as run:
            with self.assertRaises(GitHubHostError):
                github_host.save_api_token("not-a-github-token")
        run.assert_not_called()

    def test_command_environment_uses_private_token_file(self):
        import os
        import tempfile
        from pathlib import Path

        token = "ghp_" + "B" * 36
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config"
            secret_dir = config / "ai-team"
            secret_dir.mkdir(parents=True)
            target = secret_dir / "github-token"
            target.write_text(token + "\n", encoding="utf-8")
            os.chmod(secret_dir, 0o700)
            os.chmod(target, 0o600)
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(config), "GH_TOKEN": ""}, clear=False):
                env = github_host._command_env()
            self.assertEqual(env["GH_TOKEN"], token)


if __name__ == "__main__":
    unittest.main()
