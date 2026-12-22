"""核が外側に求める口。実装は adapters/ と report/ に置き、cli.py で組み立てる。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, Sequence


class AnalyzerError(Exception):
    """アダプタの異常終了、時間切れ、出力の違反。そのアダプタの対象は解析不能になる。"""


@dataclass
class ChangedFile:
    """status は added / modified / deleted / renamed。行番号はそれぞれの版のもの。"""

    status: str
    old_path: str | None
    new_path: str | None
    added_lines: set[int] = field(default_factory=set)
    removed_lines: set[int] = field(default_factory=set)

    @property
    def path(self) -> str:
        return self.new_path or self.old_path or ""


class RevisionSource(Protocol):
    def head_sha(self, root: Path) -> str: ...

    def merge_base(self, root: Path, base: str, head: str) -> str: ...

    def changed_files(self, root: Path, before: str, after: str) -> list[ChangedFile]: ...


class LanguageAnalyzer(Protocol):
    """1版ずつ解析する。戻り値は検証前の JSON。失敗は AnalyzerError。"""

    def plan(self, root: Path, settings: Path) -> object: ...

    def extract(self, root: Path, settings: Path, units: Sequence[str], files: Sequence[str],
                jobs: int | None = None) -> object: ...

    def context(self, root: Path, settings: Path, request: dict) -> object:
        """capabilities に context があるアダプタだけに呼ぶ。"""
        ...


class ReportWriter(Protocol):
    def write(self, report: dict, out_dir: Path) -> Path: ...
