import json
import unittest

from coding_agent import sessions
from coding_agent.microvm_patch import _diff_entries
from coding_agent.microvm_workspace import FileEntry
from coding_agent.session_diff import patch_preview
from tests.test_session_integration import integrate, publish
from tests.test_session_worktrees import Repository, git


def inspect(saved):
    from coding_agent.session_diff import changes
    return changes(saved.data)


class PendingPreview(unittest.TestCase):
    def test_saved_changes_show_counts_without_a_checkout_or_git(self):
        old = FileEntry("file", 0o644, b"old\n")
        new = FileEntry("file", 0o644, b"new\n")
        patch = _diff_entries({"edit": old, "delete": old}, {"edit": new, "add": new}, context=3)
        result = patch_preview(patch)
        self.assertTrue(result["pending"])
        self.assertFalse(result["truncated"])
        self.assertNotIn("branch", result)
        self.assertFalse(any(row["owned"] for row in result["files"]))
        self.assertEqual([(r["path"], r["status"], r["additions"], r["deletions"]) for r in result["files"]],
                         [("add", "A", 1, 0), ("delete", "D", 0, 1), ("edit", "M", 1, 1)])
        self.assertIn("-old\n+new", result["files"][2]["text"])

    def test_saved_changes_hide_private_paths_and_mask_contents(self):
        private = FileEntry("file", 0o644, b"private content")
        files = {path: private for path in (".env", ".cipher/config", ".codex/memo", "bad\x1bpath")}
        files["link"] = FileEntry("symlink", 0o777, b"private target")
        files["binary"] = FileEntry("file", 0o644, b"\x00private data")
        files["public"] = FileEntry("file", 0o644, b"token=hidden-value\n\x1b[31m")
        result = patch_preview(_diff_entries({}, files, context=3))
        self.assertEqual([row["path"] for row in result["files"]], ["binary", "link", "public"])
        self.assertTrue(result["truncated"])
        self.assertIn("[redacted]", str(result))
        for text in ("private", "hidden-value", "\x1b", ".cipher", ".env"):
            self.assertNotIn(text, str(result))

    def test_saved_changes_limit_file_count_and_json_size(self):
        rows = {str(i): FileEntry("file", 0o644, b"x") for i in range(101)}
        result = patch_preview(_diff_entries({}, rows, context=3))
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["files"]), 100)
        big = FileEntry("file", 0o644, ('"🐍' * 24000).encode())
        result = patch_preview(_diff_entries({}, {"big": big}, context=3))
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(json.dumps(result).encode()), 128 * 1024)
        self.assertIn("[Preview truncated]", result["files"][0]["text"])


class SessionDiff(Repository):
    def test_both_stages_new_deleted_binary_and_attribution(self):
        (self.parent / "gone.txt").write_text("gone\n")
        git(self.parent, "add", "gone.txt")
        git(self.parent, "commit", "-qm", "Add old file")
        with self.start() as saved:
            code = self.sub / "code.txt"
            code.write_text("staged\n")
            git(self.parent, "add", "app")
            code.write_text("base\n")
            (self.parent / "gone.txt").unlink()
            (self.parent / "binary").write_bytes(b"binary\x00secret")
            publish(saved, "new.md", "added\n")
            result = inspect(saved)
            self.assertEqual(result["branch"], "main")
            rows = {item["path"]: item for item in result["files"]}
            self.assertEqual(set(rows), {"app/code.txt", "gone.txt", "binary", "new.md"})
            self.assertIn("+staged", rows["app/code.txt"]["text"])
            self.assertIn("-staged", rows["app/code.txt"]["text"])
            self.assertIn("-gone", rows["gone.txt"]["text"])
            self.assertIn("Binary", rows["binary"]["text"])
            self.assertNotIn("secret", str(rows))
            self.assertFalse(rows["app/code.txt"]["owned"])
            self.assertIn("+added", rows["new.md"]["text"])
            self.assertTrue(rows["new.md"]["owned"])
            self.assertEqual({path: (row["status"], row["additions"], row["deletions"])
                              for path, row in rows.items()}, {
                "app/code.txt": ("M", 2, 2), "gone.txt": ("D", 0, 1),
                "binary": ("A", 0, 0), "new.md": ("A", 1, 0),
            })
            self.assertFalse(result["truncated"])
            (self.parent / "new.md").write_text("outside change")
            self.assertFalse(next(f["owned"] for f in inspect(saved)["files"] if f["path"] == "new.md"))

    def test_branch_name_on_clean_tree_and_literal_patch_markers(self):
        git(self.parent, "checkout", "-qb", "feature/branch")
        with self.start() as saved:
            self.assertEqual(inspect(saved), {"branch": "feature/branch", "files": [], "truncated": False})
            (self.sub / "code.txt").write_text("++ header\n-- line\n")
            row, = inspect(saved)["files"]
            self.assertEqual((row["additions"], row["deletions"]), (2, 1))

    def test_mask_sensitive_branch_names(self):
        git(self.parent, "checkout", "-qb", "feature/sk-proj-" + "A" * 44)
        with self.start() as saved:
            self.assertNotIn("A" * 44, str(inspect(saved)))

    def test_secrets_unsafe_paths_and_other_subdirectories_are_hidden(self):
        with self.start(self.sub) as saved:
            (self.parent / "sibling").write_text("outside")
            (self.sub / ".env").write_text("credential")
            (self.sub / "id_rsa").write_text("credential")
            (self.sub / "bad\x1bname").write_text("unsafe")
            (self.sub / "good").write_text("api_key=secret-value\n\x1b[31munsafe control\x07")
            (self.sub / "shortcut").symlink_to(self.sub / ".env")
            (self.sub / "code.txt").write_text("nested edit")
            rows = inspect(saved)["files"]
            paths = {r["path"] for r in rows}
            self.assertIn("good", paths)
            self.assertIn("-base", next(r["text"] for r in rows if r["path"] == "code.txt"))
            self.assertFalse({"sibling", ".env", "id_rsa", "bad\x1bname"} & paths)
            for item in rows:
                for value in ("credential", "secret-value", ".env", "\x1b", "\x00", "\x07"):
                    self.assertNotIn(value, item["text"])

    def test_merged_child_stays_visible_after_resume(self):
        with self.start() as first, self.start() as child:
            first.set_busy(False)
            publish(child, "app/code.txt", "checked")
            self.assertEqual(integrate(child).status, "integrated")
            self.assertEqual(inspect(first)["files"], [])
        with sessions.open_session({}, resume=child.id) as resumed:
            file, = inspect(resumed)["files"]
            self.assertEqual(file["path"], "app/code.txt")
            self.assertIn("+checked", file["text"])
            self.assertTrue(file["owned"])

    def test_size_limit_counts_escaped_bytes(self):
        with self.start() as saved:
            (self.sub / "big.txt").write_text('"🐍' * 24000)
            result = inspect(saved)
            self.assertTrue(result["truncated"])
            self.assertLessEqual(len(json.dumps(result).encode()), 128 * 1024)
            self.assertIn("app/big.txt", {row["path"] for row in result["files"]})
