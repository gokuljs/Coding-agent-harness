"""Transfer source edits between private Local copies at a batch boundary."""

from dataclasses import dataclass
from pathlib import Path

from .microvm_patch import _diff_entries, merge_entries
from .microvm_workspace import FileEntry
from .task_workspace import TaskWorkspace, _directory, _scan


@dataclass(frozen=True)
class LocalResult:
    original: dict[str, FileEntry]
    base: dict[str, FileEntry]
    files: dict[str, FileEntry]

    @property
    def preview(self):
        return _diff_entries(self.base, self.files, context=3).preview

    def merge(self, root: Path) -> list[str]:
        identity = root.stat()
        with _directory(root, identity) as fd:
            current = _scan(fd, source=False).files
        combined = merge_entries(self.base, current, self.files)
        patch = _diff_entries(current, combined, context=3)
        patch.apply(root, expected_root=identity)
        return [change.path for change in patch._changes]


class LocalBranch(TaskWorkspace):
    """Materialize only declared prerequisites. A sibling sees no other in-flight work."""

    def prepare(self, prerequisites: tuple[LocalResult, ...] = ()) -> Path:
        super().prepare()
        self.original = self._before.files
        self.base = self.original
        for item in prerequisites:
            inherited = merge_entries(item.original, self.base, item.base)
            self.base = merge_entries(item.base, inherited, item.files)
        patch = _diff_entries(self.original, self.base, context=3)
        patch.apply(self.path, expected_root=self._work_identity)
        return self.path

    def finish(self) -> LocalResult:
        with _directory(self.path, self._work_identity) as fd:
            files = _scan(fd, source=False).files
        return LocalResult(self.original, self.base, files)
