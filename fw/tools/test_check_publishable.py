#!/usr/bin/env python3
"""Tests of check_publishable.sh: the addresses in commits, in a repository made for each test.

    python3 -I fw/tools/test_check_publishable.py
"""
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

TOOL = pathlib.Path(__file__).resolve().with_name("check_publishable.sh")
GOOD, GITHUB, BAD = "1+me@users.noreply.github.com", "noreply@github.com", "me@example.org"


class CommitAddresses(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = pathlib.Path(tmp.name)
        # neither CI nor the settings and variables of the caller's git
        self.env = {k: v for k, v in os.environ.items() if k != "CI" and not k.startswith("GIT_")}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        self.git("init", "-q")
        tools = self.repo / "fw" / "tools"
        tools.mkdir(parents=True)
        shutil.copy(TOOL, tools)
        (self.repo / "README.md").write_text("A file to check.\n")
        self.git("add", ".")
        self.commit(BAD, BAD)           # published already: not looked at
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def git(self, *args, **env):
        return subprocess.run(["git", "-C", self.repo, *args], env={**self.env, **env}, check=True,
                              text=True, capture_output=True).stdout.strip()

    def commit(self, author, committer):
        self.git("commit", "-q", "--allow-empty", "-m", "x", GIT_AUTHOR_NAME="A", GIT_AUTHOR_EMAIL=author,
                 GIT_COMMITTER_NAME="C", GIT_COMMITTER_EMAIL=committer)
        return self.git("rev-parse", "--short", "HEAD")

    def check(self, **env):
        p = subprocess.run(["sh", self.repo / "fw" / "tools" / TOOL.name], env={**self.env, **env},
                           text=True, capture_output=True)
        return p.returncode, p.stdout

    def test_good(self):
        self.assertEqual(self.check()[0], 0)            # no new commit
        self.commit(GOOD, GOOD)
        self.commit(GOOD, GITHUB)
        rc, out = self.check()
        self.assertEqual(rc, 0, out)
        self.assertIn("check_publishable: OK", out)

    def test_bad(self):
        good = self.commit(GOOD, GOOD)
        bad = [self.commit(BAD, GOOD) + " author", self.commit(GOOD, BAD) + " committer",
               self.commit(GITHUB, GOOD) + " author", self.commit(GOOD, "x" + GITHUB) + " committer",
               self.commit(GOOD, GITHUB + ".example.org") + " committer"]
        rc, out = self.check()
        self.assertEqual(rc, 1)
        self.assertEqual(sorted(line.strip() for line in out.splitlines()[1:]), sorted(bad))
        self.assertNotIn(good, out)
        self.assertNotIn("example.org", out)

    def test_backslashes_hide_nothing(self):
        """Some shells' echo stops at \\c: the older commits would not be looked at."""
        bad = self.commit(BAD, GOOD)
        self.commit("a\\cb" + GOOD, GOOD)
        rc, out = self.check()
        self.assertEqual((rc, out.splitlines()[1:]), (1, [f"   {bad} author"]))

    def test_not_in_ci_and_not_without_origin_main(self):
        self.commit(BAD, BAD)
        self.assertEqual(self.check(CI="true")[0], 0)
        self.assertEqual(self.check()[0], 1)
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        self.assertEqual(self.check()[0], 0)

    def test_git_log_fails(self):
        self.commit(GOOD, GOOD)
        ref = self.repo / ".git" / "refs" / "remotes" / "origin" / "main"
        ref.write_text("1" * 40 + "\n")                 # a commit that this clone does not have
        rc, out = self.check()
        self.assertEqual(rc, 1)
        self.assertIn("not checked", out)
        self.assertNotIn("OK", out)


if __name__ == "__main__":
    unittest.main()
