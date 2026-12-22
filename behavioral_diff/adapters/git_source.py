"""版の取得ポートの Git 実装。"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from ..core.ports import ChangedFile


class GitError(Exception):
    pass


_HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_STATUS = {"A": "added", "D": "deleted", "M": "modified", "T": "modified", "R": "renamed", "C": "added"}


def _git(root: Path, *args: str, env: dict | None = None) -> bytes:
    command = ["git", "-C", str(root), "-c", "core.quotepath=false", *args]
    try:
        done = subprocess.run(command, capture_output=True, timeout=300, env={**os.environ, **(env or {})})
    except (OSError, subprocess.TimeoutExpired) as error:
        raise GitError(f"git を実行できません: {error}") from error
    if done.returncode != 0:
        raise GitError(f"git {args[0]} が失敗しました: {done.stderr.decode('utf-8', 'replace').strip()}")
    return done.stdout


class GitSource:
    def head_sha(self, root: Path) -> str:
        return _git(root, "rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()

    def commit_sha(self, root: Path, revision: str) -> str:
        return _git(root, "rev-parse", "--verify", "--end-of-options",
                    f"{revision}^{{commit}}").decode("ascii").strip()

    def add_worktree(self, root: Path, path: Path, commit: str) -> None:
        """作業ツリーを作る。LFS の実体は取らない。"""
        _git(root, "worktree", "add", "--detach", str(path), commit, env={"GIT_LFS_SKIP_SMUDGE": "1"})

    def remove_worktree(self, root: Path, path: Path) -> None:
        # ビルド先が未追跡で残るので --force が要る
        _git(root, "worktree", "remove", "--force", str(path))

    def merge_base(self, root: Path, base: str, head: str) -> str:
        return _git(root, "merge-base", base, head).decode("ascii").strip()

    def changed_files(self, root: Path, before: str, after: str) -> list[ChangedFile]:
        """2 コミット間の変更ファイルと行番号。パスは root からの相対。"""
        common = ("diff", "--no-color", "--no-ext-diff", "--no-textconv", "--relative", "-M")
        fields = _git(root, *common, "--name-status", "-z", before, after, "--").split(b"\0")
        files: list[ChangedFile] = []
        sections: list[int] = []  # 各ファイルがパッチに持つ節の数
        i = 0
        while i < len(fields) and fields[i]:
            code = fields[i][:1].decode("ascii")
            if code in "RC":
                old, new = fields[i + 1], fields[i + 2]
                i += 3
            else:
                old = new = fields[i + 1]
                i += 2
            old_path, new_path = old.decode("utf-8", "replace"), new.decode("utf-8", "replace")
            if code in "AC":
                old_path = None
            if code == "D":
                new_path = None
            files.append(ChangedFile(_STATUS.get(code, "modified"), old_path, new_path))
            sections.append(2 if code == "T" else 1)

        owners = [item for item, count in zip(files, sections) for _ in range(count)]
        index = -1
        for line in _git(root, *common, "-U0", before, after, "--").split(b"\n"):
            if line.startswith(b"diff --git "):
                index += 1
                continue
            hunk = _HUNK.match(line)
            if hunk and 0 <= index < len(owners):
                old_start, old_count, new_start, new_count = (
                    int(g) if g is not None else 1 for g in hunk.groups())
                owners[index].removed_lines.update(range(old_start, old_start + old_count))
                owners[index].added_lines.update(range(new_start, new_start + new_count))
        return files
