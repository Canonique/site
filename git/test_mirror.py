# SPDX-FileCopyrightText: 2026 Canonique <contact@canonique.co>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""python3 -B -m unittest discover -s git: the mirror against repositories on the disk, without GitHub."""
import contextlib
import io
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import mirror


class Mirror(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = pathlib.Path(folder.name)
        self.github = self.base / "github"
        configuration = self.base / "gitconfig"
        configuration.write_text(
            f'[url "file://{self.github}/"]\n insteadOf = https://github.com/Canonique/\n'
            "[user]\n name = t\n email = t@example.invalid\n[init]\n defaultBranch = main\n[commit]\n gpgSign = false\n"
        )
        before = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(before)))
        os.environ.update(GIT_CONFIG_GLOBAL=str(configuration), GIT_CONFIG_SYSTEM="/dev/null")
        for name, value in (("ROOT", self.base / "mirror"), ("public_repositories", lambda: self.listed)):
            self.addCleanup(setattr, mirror, name, getattr(mirror, name))
            setattr(mirror, name, value)
        mirror.ROOT.mkdir()
        self.work = self.base / "work"
        self.git(self.base, "init", "-q", str(self.work))
        self.commit("one")
        self.git(self.base, "clone", "-q", "--bare", str(self.work), str(self.github / "a.git"))
        self.git(self.work, "remote", "add", "origin", str(self.github / "a.git"))
        self.pushes = 0
        self.listed = {"a": ("main", "0")}

    def git(self, folder, *arguments):
        return subprocess.run(["git", "-C", str(folder), *arguments], check=True, text=True, capture_output=True).stdout.strip()

    def commit(self, text):
        (self.work / "file").write_text(text)
        self.git(self.work, "add", "file")
        self.git(self.work, "commit", "-q", "-m", text)
        return self.git(self.work, "rev-parse", "HEAD")

    def push(self, *arguments):
        self.git(self.work, "push", "-q", "origin", *arguments)
        self.pushes += 1
        self.listed = {"a": ("main", str(self.pushes))}

    def run_mirror(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), self.assertRaises(SystemExit) as end:
            mirror.main()
        return end.exception.code, out.getvalue()

    @property
    def copy(self):
        return mirror.ROOT / "a.git"

    def served(self):
        return self.git(self.base, "ls-remote", str(self.copy))

    def test_copies_branches_and_tags_and_follows_the_default_branch(self):
        self.git(self.work, "tag", "v1")
        self.git(self.work, "branch", "next")
        self.push("main", "next", "v1")
        self.git(self.github / "a.git", "update-ref", "refs/pull/1/head", "main")
        self.listed = {"a": ("next", "1")}
        self.assertEqual(self.run_mirror()[0], 0)
        self.assertEqual(self.git(self.copy, "symbolic-ref", "HEAD"), "refs/heads/next")
        self.assertIn("refs/tags/v1", self.served())
        self.assertNotIn("refs/pull", self.served())
        self.assertTrue((self.copy / mirror.SERVED).exists())

    def test_fetches_only_what_was_pushed_to(self):
        self.run_mirror()
        first = self.git(self.copy, "rev-parse", "main")
        self.commit("two")
        self.git(self.work, "push", "-q", "origin", "main")
        self.run_mirror()
        self.assertEqual(self.git(self.copy, "rev-parse", "main"), first)
        self.listed = {"a": ("main", "later")}
        self.run_mirror()
        self.assertNotEqual(self.git(self.copy, "rev-parse", "main"), first)

    def test_keeps_a_rewritten_branch_out_of_sight(self):
        lost = self.commit("two")
        self.push("main")
        self.run_mirror()
        self.git(self.work, "reset", "-q", "--hard", "HEAD~1")
        self.commit("other")
        self.push("--force", "main")
        self.assertIn("kept the former refs/heads/main", self.run_mirror()[1])
        kept = self.git(self.copy, "for-each-ref", "--format=%(objectname)", "refs/kept")
        self.assertEqual(kept, lost)
        self.assertNotIn(lost, self.served())
        self.git(self.copy, "cat-file", "-e", lost)
        # The next fetch does not prune it.
        self.commit("three")
        self.push("main")
        self.run_mirror()
        self.assertEqual(self.git(self.copy, "for-each-ref", "--format=%(objectname)", "refs/kept"), lost)

    def test_a_merged_branch_that_is_deleted_leaves_nothing(self):
        self.git(self.work, "branch", "topic")
        self.push("topic")
        self.run_mirror()
        self.push("--delete", "topic")
        self.assertEqual(self.run_mirror(), (0, ""))
        self.assertNotIn("topic", self.served())
        self.assertEqual(self.git(self.copy, "for-each-ref", "refs/kept"), "")

    def test_a_repository_that_is_no_longer_public_is_kept_but_not_served(self):
        self.run_mirror()
        self.listed = {"b.missing": ("main", "0")}
        code, text = self.run_mirror()
        self.assertEqual(code, 1)  # b cannot be fetched
        self.assertIn("kept but not served", text)
        self.assertFalse((self.copy / mirror.SERVED).exists())
        self.git(self.copy, "rev-parse", "main")
        self.listed = {"a": ("main", "0")}
        self.assertEqual(self.run_mirror()[0], 0)
        self.assertTrue((self.copy / mirror.SERVED).exists())

    def test_nothing_changes_when_github_does_not_answer(self):
        self.run_mirror()
        for answer in (lambda: (_ for _ in ()).throw(OSError("down")), dict):
            mirror.public_repositories = answer
            self.assertNotEqual(self.run_mirror()[0], 0)
            self.assertTrue((self.copy / mirror.SERVED).exists())


if __name__ == "__main__":
    unittest.main()
