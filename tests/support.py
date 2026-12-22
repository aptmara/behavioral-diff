"""テスト用の事実データと一時リポジトリを作る道具。"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from behavioral_diff import cli

INT_MIN, INT_MAX = "-2147483648", "2147483647"
TESTS = Path(__file__).resolve().parent


def node(kind, text, *children, slot="body", line=1, shape=None, comparisons=(), booleans=()):
    return {"kind": kind, "text": text, "slot": slot, "line": line, "shape": shape or f"{kind}:{text}",
            "comparisons": list(comparisons), "booleans": list(booleans), "children": list(children),
            "branches": 1 if kind in ("condition", "loop", "case") else 0}


def compare_op(operand, op, constant, certain=True, low=INT_MIN, high=INT_MAX):
    return {"operand": operand, "op": op, "constant": constant, "min": low, "max": high, "certain": certain}


def flatten(roots):
    """木を contracts.md の nodes にする。"""
    result = []

    def add(item, parent, order):
        ident = f"N{len(result) + 1}"
        entry = {k: v for k, v in item.items() if k != "children"}
        entry.update(id=ident, parent=parent, order=order, end_line=item["line"])
        result.append(entry)
        for index, child in enumerate(item["children"]):
            add(child, ident, index)

    for index, root in enumerate(roots):
        add(root, None, index)
    return result


def function(name, roots, path="src/a.cpp", start=1, end=20, scope="game::Player", key=None, signature="s1",
             accesses=(), **extra):
    return {"key": key or f"{scope}::{name}", "scope": scope, "name": name, "display": f"{scope}::{name}()",
            "range": {"path": path, "start": start, "end": end}, "signature_shape": signature,
            "nodes": flatten(roots), "accesses": list(accesses), "unresolved": [], **extra}


def can_jump(op, path="src/a.cpp"):
    """A01 の関数。if (grounded && stamina op 10) return true;"""
    return function("CanJump", [
        node("condition", f"grounded && stamina {op} 10",
             node("exit", "return true", slot="then", line=3), line=2,
             comparisons=[compare_op("stamina", op, "10")], booleans=["grounded"]),
        node("exit", "return false", line=4),
    ], path=path, end=5)


def settings(units, functions=(), **extra):
    return {"units": [u if isinstance(u, dict) else {"key": u, "inputs": [u]} for u in units],
            "functions": list(functions), **extra}


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), "-c", "user.name=test", "-c", "user.email=test@example.invalid",
                    "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *args],
                   check=True, capture_output=True)


def write_files(root: Path, files: dict) -> None:
    for name, content in files.items():
        path = root / name
        if content is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")


def make_repo(tmp: Path, before: dict, after: dict) -> tuple[Path, Path]:
    """同じリポジトリの作業ツリーを2つ作る。after の値が None なら削除。"""
    head, base = tmp / "head", tmp / "base"
    head.mkdir()
    git(head, "init", "-q")
    write_files(head, before)
    git(head, "add", "-A")
    git(head, "commit", "-qm", "before")
    git(head, "worktree", "add", "-q", "--detach", str(base))
    write_files(head, after)
    git(head, "add", "-A")
    git(head, "commit", "-qm", "after", "--allow-empty")
    return base, head


def run_compare(tmp: Path, monkeypatch, before: dict, after: dict, before_settings: dict, after_settings: dict,
                *extra: str):
    """戻り値は (終了値, report, summary)。"""
    return compare_repo(make_repo(tmp, before, after), tmp, monkeypatch, before_settings, after_settings, *extra)


def compare_repo(repo: tuple, tmp: Path, monkeypatch, before_settings: dict, after_settings: dict, *extra: str):
    """作成済みの作業ツリーを比べる。tmp は設定と出力の置き場。"""
    base, head = repo
    tmp.mkdir(exist_ok=True)
    for name, value in (("before.json", before_settings), ("after.json", after_settings)):
        (tmp / name).write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    existing = os.environ.get("PYTHONPATH")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(p for p in (str(TESTS), existing) if p))
    out = tmp / "out"
    code = cli.main(["compare", "--before", str(base), "--after", str(head), "--out", str(out),
                     "--before-settings", str(tmp / "before.json"), "--after-settings", str(tmp / "after.json"),
                     "--adapter", "fake_adapter", *extra])
    report_path = out / "report.json"
    report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else None
    summary = (out / "summary.md").read_text(encoding="utf-8") if report else ""
    return code, report, summary
