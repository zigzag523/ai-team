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


if __name__ == "__main__":
    unittest.main()
