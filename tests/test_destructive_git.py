import unittest

from coding_agent.destructive import destructive_git


class DestructiveGitTests(unittest.TestCase):
    def test_known_data_loss_requests_get_a_separate_prompt(self):
        for command in (
            "git reset --hard HEAD~1", "git clean -fdx", "git checkout -- src",
            "git restore .", "git rm --cached a", "git stash clear", "git stash drop",
            "git -C 'a folder' -c key=value clean -fd", "git --git-dir=.git restore a",
            "git branch -D old", "git push --force-with-lease origin main",
            "echo ok && /usr/bin/git reset --hard", "true\ngit clean -fd",
            "bash -lc 'git clean -df'", "git tag --delete old", "git commit --amend",
            "git switch --discard-changes main", "git rebase --abort",
        ):
            with self.subTest(command=command):
                self.assertTrue(destructive_git("bash", {"command": command}))

    def test_service_argv_and_terminal_input_are_checked(self):
        self.assertTrue(destructive_git("service", {"argv": ["git", "-C", "dir", "clean", "-fd"]}))
        self.assertTrue(destructive_git("terminal", {"argv": ["bash", "-c", "git restore ."]}))
        self.assertTrue(destructive_git("terminal", {"keys": "git clean -df\r"}))

    def test_inspection_and_normal_commands_remain_routine(self):
        for command in ("git status", "git --no-pager diff", "git log --oneline", "git show HEAD",
                        "git branch --list", "git stash list", "pytest -q", "git switch topic",
                        "git checkout -b topic", "echo 'git reset --hard'"):
            with self.subTest(command=command):
                self.assertFalse(destructive_git("bash", {"command": command}))
        self.assertFalse(destructive_git("write", {"content": "git clean -df"}))
