"""Unit tests for yeat_fp.updater using real temporary local git repositories."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from yeat_fp.updater import apply_update, check_for_updates, is_auto_update_enabled


def _git(args: list[str], cwd: Path) -> str:
    env = dict(os.environ)
    env["GIT_AUTHOR_NAME"] = "Test"
    env["GIT_AUTHOR_EMAIL"] = "test@example.com"
    env["GIT_COMMITTER_NAME"] = "Test"
    env["GIT_COMMITTER_EMAIL"] = "test@example.com"
    env["GIT_TERMINAL_PROMPT"] = "0"
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return (proc.stdout or "").strip()


class TestUpdater(unittest.TestCase):
    def _make_remote_and_clone(self, root: Path) -> tuple[Path, Path, Path]:
        bare = root / "remote.git"
        author = root / "author"
        clone = root / "clone"
        _git(["init", "--bare", "-b", "main", str(bare)], root)
        _git(["clone", str(bare), str(author)], root)
        _git(["checkout", "-b", "main"], author)
        (author / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        (author / "README.md").write_text("v1\n", encoding="utf-8")
        _git(["add", "."], author)
        _git(["commit", "-m", "initial commit"], author)
        _git(["push", "-u", "origin", "main"], author)
        _git(["clone", str(bare), str(clone)], root)
        return bare, author, clone

    def test_check_and_apply_fast_forward_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            _, author, clone = self._make_remote_and_clone(Path(tmpdir))

            up_status = check_for_updates(clone, fetch=True)
            self.assertTrue(up_status.is_git_repo)
            self.assertTrue(up_status.git_available)
            self.assertFalse(up_status.update_available)
            self.assertEqual(up_status.commits_behind, 0)

            (author / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            _git(["add", "app.py"], author)
            _git(["commit", "-m", "bump value to 2"], author)
            _git(["push", "origin", "main"], author)

            behind = check_for_updates(clone, fetch=True)
            self.assertTrue(behind.update_available)
            self.assertTrue(behind.can_auto_update)
            self.assertEqual(behind.commits_behind, 1)
            self.assertEqual(behind.behind_subjects, ["bump value to 2"])

            res = apply_update(clone, fetch=True, install_deps=False)
            self.assertTrue(res.updated)
            self.assertTrue(res.restart_required)
            self.assertIn("app.py", res.changed_files)
            self.assertEqual((clone / "app.py").read_text(encoding="utf-8"), "VALUE = 2\n")

    def test_dirty_worktree_refuses_update_and_preserves_edits(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            _, author, clone = self._make_remote_and_clone(Path(tmpdir))

            (author / "README.md").write_text("v2\n", encoding="utf-8")
            _git(["add", "README.md"], author)
            _git(["commit", "-m", "update readme"], author)
            _git(["push", "origin", "main"], author)

            (clone / "README.md").write_text("local edit\n", encoding="utf-8")

            st = check_for_updates(clone, fetch=True)
            self.assertTrue(st.dirty)
            self.assertTrue(st.update_available)
            self.assertFalse(st.can_auto_update)

            res = apply_update(clone, fetch=True, install_deps=False)
            self.assertFalse(res.updated)
            self.assertEqual(res.skipped_reason, "dirty_worktree")
            self.assertEqual((clone / "README.md").read_text(encoding="utf-8"), "local edit\n")

    def test_non_git_directory_returns_clean_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            plain = Path(tmpdir) / "zip_install"
            plain.mkdir()
            st = check_for_updates(plain, fetch=True)
            self.assertFalse(st.is_git_repo)
            self.assertFalse(st.update_available)

            res = apply_update(plain, fetch=True, install_deps=False)
            self.assertFalse(res.updated)
            self.assertEqual(res.skipped_reason, "not_git_repo")

    def test_auto_update_env_opt_out(self) -> None:
        with mock.patch("yeat_fp.updater.load_env"):
            with mock.patch.dict(os.environ, {"YEAT_FP_AUTO_UPDATE": "0"}, clear=False):
                self.assertFalse(is_auto_update_enabled())
            with mock.patch.dict(os.environ, {"YEAT_FP_AUTO_UPDATE": "false"}, clear=False):
                self.assertFalse(is_auto_update_enabled())
            with mock.patch.dict(os.environ, {"YEAT_FP_AUTO_UPDATE": "1"}, clear=False):
                self.assertTrue(is_auto_update_enabled())


if __name__ == "__main__":
    unittest.main()
