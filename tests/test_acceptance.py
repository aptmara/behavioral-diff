"""受け入れ条件を、一時 git リポジトリと偽アダプタで CLI から確かめる。"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from support import TESTS, can_jump, compare_repo, function, make_repo, node, run_compare, settings

A = {"src/a.cpp": "l1\nstamina >= 10\nl3\nl4\nl5\n"}
A_CHANGED = {"src/a.cpp": "l1\nstamina > 10\nl3\nl4\nl5\n"}


def kinds(report):
    return [w["kind"] for w in report["warnings"]]


@pytest.fixture(scope="module")
def repo(tmp_path_factory):
    """A / A_CHANGED の作業ツリー。作るのに時間がかかるので共有する（読むだけ）。"""
    return make_repo(tmp_path_factory.mktemp("repo"), A, A_CHANGED)


def a01(repo, tmp_path, monkeypatch, **extra):
    return compare_repo(repo, tmp_path, monkeypatch,
                       settings(["src/a.cpp"], [can_jump(">=")], **extra),
                       settings(["src/a.cpp"], [can_jump(">")], **extra))


def test_a01_boundary_change(repo, tmp_path, monkeypatch):
    code, report, summary = a01(repo, tmp_path, monkeypatch)
    assert code == 0
    assert report["summary"]["changed"] == 1
    (changed,) = report["functions"]
    assert (changed["id"], changed["short_name"], changed["status"]) == ("F001", "Player::CanJump", "static_only")
    (change,) = changed["changes"]
    assert (change["id"], change["kind"]) == ("D001", "condition_changed")
    assert change["candidates"] == {"stamina": ["9", "10", "11"], "grounded": ["true", "false"]}
    assert changed["structure"]["lines"] == {"added": 1, "removed": 1}
    assert changed["configs"] == ["C001"]
    head = summary.split("<details>")[0]
    assert "stamina &gt;= 10 → grounded &amp;&amp; stamina &gt; 10" in head
    assert "stamina = 9, 10, 11" in head and "未実行" in head


def test_a03_formatting_only(tmp_path, monkeypatch):
    moved = can_jump(">=")
    moved["range"].update(start=3, end=7)
    for item in moved["nodes"]:
        item["line"] += 2
        item["end_line"] += 2
    after = {"src/a.cpp": "// comment\n\n" + A["src/a.cpp"]}
    code, report, summary = run_compare(tmp_path, monkeypatch, A, after,
                                        settings(["src/a.cpp"], [can_jump(">=")]),
                                        settings(["src/a.cpp"], [moved]))
    assert code == 0
    assert report["functions"] == [] and report["warnings"] == []
    assert report["summary"]["units_ok"] == report["summary"]["units_total"] == 1
    assert report["summary"]["unchanged"] == 1
    assert report["files"][0]["unchanged_functions"][0]["short_name"] == "Player::CanJump"
    assert "構造差分は 0件" in summary


def test_a04_shared_header_is_aggregated(tmp_path, monkeypatch):
    units = [{"key": "a.cpp", "inputs": ["a.cpp", "h.h"]},
             {"key": "b.cpp", "inputs": ["b.cpp", "h.h"]},
             {"key": "c.cpp", "config": "K2", "inputs": ["c.cpp", "h.h"]}]
    configs = {"K1": "plain", "K2": "debug"}

    def facts(op, debug_text):
        same = can_jump(op, path="h.h")
        same["in"] = ["K1"]
        other = function("Trace", [node("call", debug_text)], path="h.h", start=10, end=11)
        other["in"] = ["K2"]
        return settings(units, [same, other], configs=configs)

    files = {"a.cpp": "a\n", "b.cpp": "b\n", "c.cpp": "c\n", "h.h": "1\n"}
    code, report, _ = run_compare(tmp_path, monkeypatch, files, {"h.h": "2\n"},
                                  facts(">=", "Log(1)"), facts(">", "Log(2)"))
    assert code == 0
    assert [f["short_name"] for f in report["functions"]] == ["Player::CanJump", "Player::Trace"]
    names = {c["id"]: c["after"]["name"] for c in report["configs"]}
    assert [[names[c] for c in f["configs"]] for f in report["functions"]] == [["plain"], ["debug"]]


def two_files(failed_after):
    units = [{"key": "a.cpp", "inputs": ["a.cpp"]},
             {"key": "b.cpp", "inputs": ["b.cpp"], "status": "failed" if failed_after else "ok"}]
    return units


def test_a05_failed_unit_is_not_removal(tmp_path, monkeypatch):
    before_fn = [can_jump(">=", "a.cpp"), function("Run", [node("call", "Go()")], path="b.cpp")]
    after_fn = [can_jump(">", "a.cpp"), function("Run", [node("call", "Stop()")], path="b.cpp")]
    code, report, summary = run_compare(
        tmp_path, monkeypatch, {"a.cpp": "1\n", "b.cpp": "1\n"}, {"a.cpp": "2\n", "b.cpp": "2\n"},
        settings(two_files(False), before_fn), settings(two_files(True), after_fn))
    assert code == 0
    assert [f["short_name"] for f in report["functions"]] == ["Player::CanJump"]
    assert report["summary"]["removed"] == 0
    assert (report["summary"]["units_ok"], report["summary"]["units_failed"]) == (1, 1)
    (warning,) = report["warnings"]
    assert (warning["kind"], warning["path"]) == ("unit_failed", "b.cpp")
    assert "missing.h" in warning["detail"]
    assert [f["analyzed"] for f in report["files"]] == [True, False]
    assert "欠落があります" in summary


def test_a05_all_after_failed_is_error(repo, tmp_path, monkeypatch):
    code, report, summary = compare_repo(
        repo, tmp_path, monkeypatch, settings(["src/a.cpp"], [can_jump(">=")]),
        settings([{"key": "src/a.cpp", "inputs": ["src/a.cpp"], "status": "failed"}]))
    assert code == 2
    assert report["functions"] == [] and kinds(report) == ["unit_failed"]
    assert "差分なしとは判断できません" in summary


def test_a11_before_only_failure(repo, tmp_path, monkeypatch):
    for index, fault in enumerate(({"plan": "crash"}, {"extract": "bad_json"})):
        code, report, summary = compare_repo(
            repo, tmp_path / str(index), monkeypatch,
            settings(["src/a.cpp"], [can_jump(">=")], fault=fault),
            settings(["src/a.cpp"], [can_jump(">")]))
        assert code == 0
        assert report["functions"] == [] and report["summary"]["added"] == 0
        assert kinds(report) == ["before_failed"]
        assert report["summary"]["units_failed"] == 1
        assert "比較できませんでした" in summary and "変更後の解析成功 1 / 1 単位" in summary


def test_after_plan_crash_and_timeout_are_errors(repo, tmp_path, monkeypatch):
    for index, fault in enumerate(({"plan": "crash"}, {"extract": "sleep"})):
        code, report, _ = compare_repo(
            repo, tmp_path / str(index), monkeypatch, settings(["src/a.cpp"], [can_jump(">=")]),
            settings(["src/a.cpp"], [can_jump(">")], fault=fault), "--timeout", "2")
        assert code == 2
        assert report["functions"] == [] and report["summary"]["removed"] == 0
        assert kinds(report) == ["unit_failed"]


def test_contract_violation_makes_adapter_unanalyzable(repo, tmp_path, monkeypatch):
    bad = can_jump(">")
    bad["range"]["path"] = "src/a.cpp"
    bad["nodes"][1]["parent"] = "N99"
    code, report, _ = compare_repo(repo, tmp_path, monkeypatch,
                                  settings(["src/a.cpp"], [can_jump(">=")]),
                                  settings(["src/a.cpp"], [bad]))
    assert code == 2
    assert report["functions"] == [] and "N99" in report["warnings"][0]["detail"]


def test_a18_unsupported_language(tmp_path, monkeypatch):
    mixed = tmp_path / "mixed"
    mixed.mkdir()
    code, report, summary = run_compare(
        mixed, monkeypatch, {**A, "tool.py": "1\n", "readme.md": "1\n"},
        {**A_CHANGED, "tool.py": "2\n", "readme.md": "2\n"},
        settings(["src/a.cpp"], [can_jump(">=")]), settings(["src/a.cpp"], [can_jump(">")]))
    assert code == 0
    assert report["summary"]["changed"] == 1 and report["summary"]["unsupported_files"] == 1
    assert kinds(report) == ["unsupported_language"]

    only = tmp_path / "only"
    only.mkdir()
    code, report, summary = run_compare(
        only, monkeypatch, {**A, "日本語 名.cs": "1\n"}, {"日本語 名.cs": "2\n"},
        settings(["src/a.cpp"]), settings(["src/a.cpp"]))
    assert code == 0
    assert report["summary"]["unsupported_files"] == 1
    assert "日本語 名.cs" in report["warnings"][0]["detail"]
    assert "差分なしとは判断できません" in summary
    assert "構造差分は 0件" not in summary and "対象なし" not in summary


def test_a19_unclaimed_capabilities(repo, tmp_path, monkeypatch):
    code, report, summary = a01(repo, tmp_path, monkeypatch, capabilities=["statements"])
    assert code == 0
    assert report["adapters"][0]["capabilities"] == ["statements"]
    assert report["functions"][0]["changes"][0]["candidates"] == {}
    for label in ("入力候補: 現在は未対応", "経路: 現在は未対応", "メンバ変数の読み書き: 現在は未対応"):
        assert label in summary
    # paths が未申告なら、流れは出さず差の一覧だけを残す
    assert report["functions"][0]["flow"] == [] and report["functions"][0]["changes"]


def test_japanese_paths_rename_and_unresolved(tmp_path, monkeypatch):
    body = "".join(f"line {i}\n" for i in range(20))
    units_before = [{"key": "元.cpp", "inputs": ["元.cpp"]}]
    units_after = [{"key": "先.cpp", "inputs": ["先.cpp"]}]
    code, report, _ = run_compare(
        tmp_path, monkeypatch, {"元.cpp": body, "orphan.h": "1\n"},
        {"元.cpp": None, "先.cpp": body.replace("line 1\n", "changed\n"), "orphan.h": "2\n"},
        settings(units_before, [can_jump(">=", "元.cpp")]), settings(units_after, [can_jump(">", "先.cpp")]))
    assert code == 0
    renamed = next(f for f in report["files"] if f["path"] == "先.cpp")
    assert (renamed["status"], renamed["lines"], renamed["functions"]) == (
        "renamed", {"added": 1, "removed": 1}, ["F001"])
    assert [(w["kind"], w["path"]) for w in report["warnings"]] == [("unresolved_file", "orphan.h")]


def test_module_entry_point_and_render(repo, tmp_path, monkeypatch):
    a01(repo, tmp_path, monkeypatch)
    root = TESTS.parent
    env = dict(os.environ, PYTHONPATH=str(root))
    done = subprocess.run(
        [sys.executable, "-m", "behavioral_diff", "render", "--report", str(tmp_path / "out" / "report.json"),
         "--out", str(tmp_path / "again")], cwd=tmp_path, env=env, capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    assert (tmp_path / "again" / "summary.md").read_text(encoding="utf-8") == (
        tmp_path / "out" / "summary.md").read_text(encoding="utf-8")


def test_merge_base(repo):
    from behavioral_diff.adapters.git_source import GitSource

    base, head = repo
    source = GitSource()
    assert source.merge_base(head, source.head_sha(base), source.head_sha(head)) == source.head_sha(base)


def test_token_only_difference_is_not_reported_as_unchanged(tmp_path, monkeypatch):
    units = [{"key": "a.cpp", "inputs": ["a.cpp", "h.h"]}, {"key": "b.cpp", "inputs": ["b.cpp", "h.h"]}]

    def facts(tokens):
        extra = {"tokens": tokens} if tokens else {}
        return settings(units, [function("Run", [node("call", "Go()")], path="h.h", **extra)])

    files = {"a.cpp": "a\n", "b.cpp": "b\n", "h.h": "1\n"}
    repo = make_repo(tmp_path, files, {"h.h": "2\n"})
    code, report, summary = compare_repo(repo, tmp_path / "differ", monkeypatch, facts("t1"), facts("t2"))
    assert code == 0 and report["functions"] == []
    (warning,) = report["warnings"]
    assert (warning["kind"], warning["path"], warning["message"], warning["detail"]) == (
        "unclassified_changed", "h.h", "関数内に分類できない変更があります", "game::Player::Run()")
    assert (report["summary"]["unchanged"], report["summary"]["unclassified"]) == (0, 1)
    assert report["files"][0]["unchanged_functions"] == []
    assert "分類できない変更 1関数" in summary and "構造差分は 0件" not in summary
    page = (tmp_path / "differ" / "out" / "index.html").read_text(encoding="utf-8")
    assert '<div class="cell none" style="inset:0"><span>分類できない変更</span>' in page
    assert "解析できた範囲に、関数の変更はありません" not in page and "解析できた単位" in page

    # tokens を出さないアダプタは、今までどおり
    code, report, _ = compare_repo(repo, tmp_path / "without", monkeypatch, facts(None), facts(None))
    assert report["warnings"] == [] and (report["summary"]["unchanged"], report["summary"]["unclassified"]) == (1, 0)
