"""準備の加工と CI の本体。準備は差し替えて試す。最後の1件だけ cmake と MSVC を使う。"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from behavioral_diff import ci
from behavioral_diff.adapters.cpp_clang import prepare, project
from behavioral_diff.adapters.git_source import GitError, GitSource

from support import git, write_files

REPO = Path(__file__).resolve().parents[1]


def source(op):
    return f"int Judge(int x)\n{{\n    if (x {op} 10)\n        return 1;\n    return 0;\n}}\n"


# ---- compile_commands の加工


def entry(tree, name, output, *extra):
    build = tree / prepare.BUILD_DIR
    return {"directory": str(build), "file": str(tree / name), "output": output,
            "arguments": ["cl.exe", "/nologo", *extra, "/Fo" + output, "-c", str(tree / name)]}


def test_convert_replaces_pch_and_fixes_defines(tmp_path):
    header = tmp_path / prepare.BUILD_DIR / "CMakeFiles" / "app.dir" / "cmake_pch.hxx"
    header.parent.mkdir(parents=True)
    own = (tmp_path / "src" / "pch.h").as_posix()
    header.write_text(f'#pragma system_header\n#ifdef __cplusplus\n#include <vector>\n#include "{own}"\n#endif\n',
                      encoding="utf-8")
    item = entry(tmp_path, "src/a.cpp", "CMakeFiles/app.dir/src/a.cpp.obj",
                 f"/Yu{header}", f"/Fp{header}.pch", f"/FI{header}", "/fp:fast",
                 '-DCOMMIT="abc123"', "/D", "NUMBER=42", "-DKEEP=7", "/DCOMMIT_LONG=1", "-DFLAG")
    (result,), _ = prepare.convert([item], tmp_path, ignore_defines=["COMMIT", "NUMBER", "FLAG"])
    args = result["arguments"]
    assert not [a for a in args if a.startswith(("/Yu", "/Fp"))] and "/fp:fast" in args
    assert [a for a in args if a.startswith("/FI")] == ["/FIvector", "/FI" + own]
    assert '-DCOMMIT="ignored"' in args and args[args.index("/D") + 1] == "NUMBER=0"
    assert {"-DKEEP=7", "/DCOMMIT_LONG=1", "-DFLAG"} <= set(args)


def test_convert_selects_targets_and_excludes_outside(tmp_path):
    tree = tmp_path / "tree"
    entries = [
        entry(tree, "src/a.cpp", "CMakeFiles\\DX_GAME.dir\\src\\a.cpp.obj"),
        entry(tree, "src/b.cpp", "sub/CMakeFiles/GAME.dir/src/b.cpp.obj"),
        entry(tree, "src/c.cpp", "CMakeFiles/other.dir/src/c.cpp.obj"),
        entry(tree, f"{prepare.BUILD_DIR}/CMakeFiles/GAME.dir/cmake_pch.cxx",
              "CMakeFiles/GAME.dir/cmake_pch.cxx.obj"),
        entry(tree, f"{prepare.BUILD_DIR}/_deps/dep/d.cpp", "CMakeFiles/GAME.dir/d.cpp.obj"),
        entry(tree, "../outside.cpp", "CMakeFiles/GAME.dir/outside.cpp.obj"),
    ]

    def names(**options):
        return [Path(e["file"]).name for e in prepare.convert(entries, tree, **options)[0]]

    assert names() == ["a.cpp", "b.cpp", "c.cpp"]
    (note,) = prepare.convert(entries, tree)[1]
    assert "outside.cpp" in note
    assert names(targets=["GAME"]) == ["b.cpp"]
    assert names(targets=["DX_GAME", "other"]) == ["a.cpp", "c.cpp"]
    with pytest.raises(prepare.PrepareError, match="NOTHING"):
        names(targets=["NOTHING"])


def test_pch_includes_become_absolute_in_order(tmp_path):
    header = tmp_path / prepare.BUILD_DIR / "CMakeFiles" / "app.dir" / "cmake_pch.hxx"
    write_files(tmp_path, {"inc/cfg.h": "", "sys/sys.h": "", "builtin/sys.h": "",
                           f"{prepare.BUILD_DIR}/CMakeFiles/app.dir/near.h": ""})
    header.write_text('#include <sys.h>\n#include "near.h"\n#include <cfg.h>\n#include <none.h>\n',
                      encoding="utf-8")
    item = entry(tmp_path, "a.cpp", "a.obj", "-external:I" + str(tmp_path / "other"), "/I", str(tmp_path / "inc"),
                 f"/FI{header}", r"@CMakeFiles\app.dir\a.cpp.obj.modmap")
    (result,), _ = prepare.convert([item], tmp_path, include_dirs=[str(tmp_path / "builtin"), str(tmp_path / "sys")])
    forced = [a for a in result["arguments"] if a.startswith("/FI")]
    assert forced == ["/FI" + str(tmp_path / "builtin" / "sys.h"), "/FI" + str(header.parent / "near.h"),
                      "/FI" + str(tmp_path / "inc" / "cfg.h"), "/FInone.h"]
    assert not [a for a in result["arguments"] if a.startswith("@")]


def test_relative_forced_include_is_an_input_or_unresolved(tmp_path):
    write_files(tmp_path, {"inc/cfg.h": "#define A 1\n", "build/near.h": "", "a.cpp": "int a;\n"})
    prepare.write_json(tmp_path / "db.json", [{
        "directory": str(tmp_path / "build"), "file": str(tmp_path / "a.cpp"),
        "arguments": ["cl", "/I" + str(tmp_path / "inc"), "/FIcfg.h", "/FInear.h", "/FInone.h"]}])
    plan = project.Project(str(tmp_path), {"compile_commands": str(tmp_path / "db.json")}).plan()
    (unit,) = plan["units"]
    assert {"inc/cfg.h", "build/near.h"} <= unit["inputs"].keys()
    assert unit["unresolved_inputs"] == ["none.h"]


def test_missing_part_of_targets(tmp_path):
    entries = [entry(tmp_path, "a.cpp", "CMakeFiles/app.dir/a.cpp.obj")]
    with pytest.raises(prepare.PrepareError, match="ap2"):
        prepare.convert(entries, tmp_path, targets=["app", "ap2"])
    result, (note,) = prepare.convert(entries, tmp_path, targets=["app", "ap2"], require_targets=False)
    assert len(result) == 1 and "ap2" in note


def test_configure_disables_module_scan_and_hides_secrets(tmp_path, monkeypatch):
    seen = {}

    def popen(command, env, **kwargs):
        seen.update(command=command, env=env)
        raise OSError("止める")

    monkeypatch.setattr(prepare.shutil, "which", lambda *args, **kwargs: "cmake")
    monkeypatch.setattr(prepare.subprocess, "Popen", popen)
    blocked = [*prepare.BLOCKED_ENV, "ACTIONS_RUNTIME_TOKEN", "BEHAVIORAL_DIFF_TITLE"]
    with pytest.raises(prepare.PrepareError):
        prepare.configure(tmp_path, {"PATH": "p", "GITHUB_WORKSPACE": "w", **dict.fromkeys(blocked, "x")},
                          ["-DCMAKE_CXX_SCAN_FOR_MODULES=ON"])
    command = seen["command"]
    assert command.index("-DCMAKE_CXX_SCAN_FOR_MODULES=OFF") < command.index("-DCMAKE_CXX_SCAN_FOR_MODULES=ON")
    assert not set(blocked) & seen["env"].keys()
    assert {"PATH", "GITHUB_WORKSPACE", "GIT_LFS_SKIP_SMUDGE"} <= seen["env"].keys()


def test_missing_pch_header_is_error(tmp_path):
    item = entry(tmp_path, "a.cpp", "a.obj", f"/FI{tmp_path / 'none' / 'cmake_pch.hxx'}")
    with pytest.raises(prepare.PrepareError, match="PCH"):
        prepare.convert([item], tmp_path)


def test_toolset_is_validated():
    with pytest.raises(prepare.PrepareError, match="不正"):
        prepare.msvc_environment('14.44" & echo x')


# ---- CI の本体


def make_history(tmp: Path) -> tuple[Path, str, str]:
    """共通祖先のあと、base 側も head 側も進んだ履歴。戻り値は (repo, 共通祖先, base)。head は HEAD。"""
    repo = tmp / "repo"
    repo.mkdir()

    def commit(files, message):
        write_files(repo, files)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", message)
        return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True,
                              text=True).stdout.strip()

    git(repo, "init", "-q")
    root = commit({"src/a.cpp": source(">="), "src/b.cpp": "int B() { return 1; }\n"}, "root")
    git(repo, "branch", "work")
    base = commit({"src/b.cpp": "int B() { return 2; }\n"}, "base ahead")
    git(repo, "checkout", "-q", "work")
    commit({"src/a.cpp": source(">")}, "head")
    return repo, root, base


@pytest.fixture(scope="module")
def history(tmp_path_factory):
    return make_history(tmp_path_factory.mktemp("history"))


def fake_prepare(fail=(), notes=()):
    """cmake の代わりに、ソースをそのまま並べた設定を書く。fail の版は失敗する。"""
    def run(tree, out, *args, **kwargs):
        (tree / prepare.BUILD_DIR).mkdir()
        (tree / prepare.BUILD_DIR / "untracked.txt").write_text("x", encoding="utf-8")
        if tree.name in fail:
            raise prepare.PrepareError(f"cmake の設定に失敗しました（{tree.name}）\nCMake Error: 二行目")
        out.mkdir(parents=True, exist_ok=True)
        entries = [{"directory": str(tree), "file": str(path),
                    "arguments": ["clang-cl", "/std:c++20", "/c", str(path)]}
                   for path in sorted((tree / "src").glob("*.cpp"))]
        prepare.write_json(out / "compile_commands.json", entries)
        prepare.write_json(out / "settings.json", {"compile_commands": str(out / "compile_commands.json"),
                                                   "notes": list(notes)})
        return out / "settings.json"
    return run


def run_ci(history, tmp_path, monkeypatch, *extra, fail=(), base=None, notes=()):
    repo, _, ahead = history
    monkeypatch.setattr(prepare, "prepare", fake_prepare(fail, notes))
    summary = tmp_path / "step_summary.md"
    code = ci.main(["--repo", str(repo), "--base", base or ahead, "--head", "HEAD", "--out", str(tmp_path / "out"),
                    "--work", str(tmp_path / "work"), "--summary-file", str(summary), "--jobs", "1", *extra])
    report_path = tmp_path / "out" / "report.json"
    report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.exists() else None
    return code, report, summary.read_text(encoding="utf-8") if summary.exists() else ""


def worktrees(repo):
    done = subprocess.run(["git", "-C", str(repo), "worktree", "list"], check=True, capture_output=True)
    return len(done.stdout.splitlines())


def test_compares_with_merge_base_and_cleans_up(history, tmp_path, monkeypatch):
    code, report, summary = run_ci(history, tmp_path, monkeypatch)
    assert code == 0
    assert report["comparison"]["before"] == history[1]
    assert [f["path"] for f in report["files"]] == ["src/a.cpp"]  # base 側だけの変更は入らない
    assert report["summary"]["changed"] == 1 and report["warnings"] == []
    assert summary == (tmp_path / "out" / "summary.md").read_text(encoding="utf-8")
    assert not (tmp_path / "work" / "before").exists() and not (tmp_path / "work" / "after").exists()
    assert worktrees(history[0]) == 1


def test_keep_and_existing_folder(history, tmp_path, monkeypatch):
    repo = history[0]
    try:
        assert run_ci(history, tmp_path, monkeypatch, "--keep")[0] == 0
        assert worktrees(repo) == 3
        code, report, summary = run_ci(history, tmp_path, monkeypatch)
        assert code == 2 and report is None and "すでにあります" in summary
        assert (tmp_path / "work" / "before" / "src" / "a.cpp").exists()  # 勝手に消さない
    finally:
        for side in ("before", "after"):
            git(repo, "worktree", "remove", "--force", str(tmp_path / "work" / side))


def test_empty_base_and_head(tmp_path):
    summary = tmp_path / "summary.md"
    assert ci.main(["--base=", "--head=", "--out", str(tmp_path / "out"), "--work", str(tmp_path / "work"),
                    "--summary-file", str(summary)]) == 2
    assert "base と head の指定がありません" in summary.read_text(encoding="utf-8")


@pytest.mark.parametrize("base", ["0" * 40, "--all"])
def test_missing_history(history, tmp_path, monkeypatch, base):
    code, report, summary = run_ci(history, tmp_path, monkeypatch, f"--base={base}", base="x")
    assert code == 2 and report is None
    assert "fetch-depth: 0" in summary
    assert worktrees(history[0]) == 1


def test_after_prepare_failure_is_error(history, tmp_path, monkeypatch):
    code, report, summary = run_ci(history, tmp_path, monkeypatch, fail=("after",))
    assert code == 2
    (warning,) = report["warnings"]
    assert warning["kind"] == "unit_failed"
    assert "cmake の設定に失敗しました（after） CMake Error: 二行目" in warning["detail"]
    assert "cmake の設定に失敗しました" in summary
    assert worktrees(history[0]) == 1


def test_before_prepare_failure_is_warning(history, tmp_path, monkeypatch):
    code, report, summary = run_ci(history, tmp_path, monkeypatch, fail=("before",))
    assert code == 0
    assert [w["kind"] for w in report["warnings"]] == ["before_failed"]
    assert "cmake の設定に失敗しました（before）" in report["warnings"][0]["detail"]
    assert "比較できませんでした" in summary


def test_notes_are_shown_as_unchecked(history, tmp_path, monkeypatch):
    code, report, summary = run_ci(history, tmp_path, monkeypatch, notes=["作業ツリー外のソース 1件は解析していません: x.cpp"])
    assert code == 0
    assert [w["kind"] for w in report["warnings"]] == ["not_analyzed", "not_analyzed"]
    assert "x.cpp" in summary and "欠落があります" in summary
    assert "解析していないもの" in (tmp_path / "out" / "index.html").read_text(encoding="utf-8")


def test_after_failure_without_cpp_change_is_error(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    for text in ("a", "b"):
        write_files(repo, {"src/a.cpp": source(">"), "CMakeLists.txt": text})
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", text)
    code, report, summary = run_ci((repo, "", "HEAD~1"), tmp_path, monkeypatch, fail=("after",))
    assert code == 2
    assert [w["kind"] for w in report["warnings"]] == ["unit_failed"] and "差分なしとは判断できません" in summary


def test_merge_commit_first_parent_as_base(history, tmp_path, monkeypatch):
    repo = history[0]
    code, report, _ = run_ci(history, tmp_path, monkeypatch, base="HEAD^1")
    assert code == 0 and report["comparison"]["before"] == GitSource().commit_sha(repo, "HEAD~1")
    (tmp_path / "missing").mkdir()
    code, report, summary = run_ci(history, tmp_path / "missing", monkeypatch, base="0" * 40 + "^1")
    assert code == 2 and report is None
    assert "マージコミット" in summary and "fetch-depth: 0" in summary
    for value in ("--all", "--output=x^1"):
        with pytest.raises(GitError):
            GitSource().commit_sha(repo, value)


def test_special_characters_in_title(history, tmp_path, monkeypatch):
    title = "--help \"q\" 'a' $(x) `y` | <b> @user #1 & %PATH%"
    monkeypatch.setenv("BEHAVIORAL_DIFF_TITLE", title)
    code, report, summary = run_ci(history, tmp_path, monkeypatch)
    assert code == 0
    assert report["title"] == title
    assert "&lt;b&gt;" in summary and "<b>" not in summary and "@user" not in summary


def test_inputs_from_environment(monkeypatch):
    seen = {}
    monkeypatch.setattr(ci, "_run", lambda args: seen.update(vars(args)) or 0)
    for name, value in (("BASE", "a"), ("HEAD", "b"), ("OUT", "o"), ("WORK", "w"),
                        ("CMAKE_ARGS", "-DA=1\r\n\r\n -DB=x y \n"), ("TARGETS", "DX_GAME")):
        monkeypatch.setenv(ci.ENV_PREFIX + name, value)
    assert ci.main([]) == 0
    assert (seen["cmake_arg"], seen["target"], seen["ignore_define"]) == (["-DA=1", "-DB=x y"], ["DX_GAME"], [])
    assert ci.main(["--cmake-arg", "-DC=2"]) == 0 and seen["cmake_arg"] == ["-DC=2"]


def test_truncate_summary():
    short = "## 題\n本文\n"
    assert ci.truncate_summary(short) == short
    text = "| 表 |\n|---|\n" + "| 行の内容 |\n" * 100 + "<details>\n<pre>\n" + "長い行\n" * 500 + "</pre>\n</details>\n"
    result = ci.truncate_summary(text, 3000)
    assert len(result.encode("utf-8")) <= 3000
    assert result.endswith("</pre>\n</details>\n\n" + ci.TRUNCATED + "\n")
    body = result.split("</pre>")[0].splitlines()
    assert set(body[-10:]) == {"長い行"}  # 行の途中で切らない
    table = ci.truncate_summary(text, 600)
    assert table.endswith("| 行の内容 |\n\n" + ci.TRUNCATED + "\n")


@pytest.mark.parametrize("path", ["action.yml", "comment/action.yml", ".github/workflows/pr.yml"])
def test_action_yml_has_no_expressions_in_run_and_pins_actions(path):
    lines = (REPO / path).read_text(encoding="utf-8").splitlines()
    block = None  # run: | の字下げ
    for line in lines:
        indent = len(line) - len(line.lstrip())
        if block is not None and (not line.strip() or indent > block):
            assert "${{" not in line, line
            continue
        block = None
        found = re.match(r"\s*(- )?run:(.*)", line)
        if found:
            assert "${{" not in found[2], line
            if found[2].strip().startswith(("|", ">")):
                block = line.index("run:")
    uses = [m[1] for m in (re.search(r"\buses:\s*(\S+)", line) for line in lines) if m]
    assert all(re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", u) for u in uses
               if u not in ("./.behavioral-diff-action", "./comment")), uses
    if path == "action.yml":
        assert uses and any("format('{0}^1', github.sha)" in line for line in lines)


def test_reusable_workflow_keeps_pr_code_away_from_the_write_token():
    text = (REPO / ".github" / "workflows" / "pr.yml").read_text(encoding="utf-8")
    compare, comment = text.split("\n  compare:\n")[1].split("\n  comment:\n")
    assert "\npermissions: {}\n" in text and "write" not in compare
    # 取り消されたときも動かし、前の結果を残さない
    assert "if: ${{ always() && " in comment
    # 投稿のジョブで取るのは、この Action 自身だけ
    assert comment.count("actions/checkout@") == 1 and "repository: ${{ job.workflow_repository }}" in comment
    assert text.count("persist-credentials: false") == text.count("actions/checkout@") == 3
    # 呼び出しの入力は、Action にある名前だけを同じ既定値で渡す
    action = (REPO / "action.yml").read_text(encoding="utf-8")
    passed = re.findall(r"^          ([\w-]+): \$\{\{ inputs\.([\w-]+) \}\}$", compare, re.M)
    assert len(passed) == 4 and all(a == b and f"\n  {a}:\n" in action for a, b in passed)
    # 利用側の例は、呼ばれる側が使う権限をすべて渡す
    example = (REPO / "examples" / "behavioral-diff.yml").read_text(encoding="utf-8")
    for permission in ("contents: read", "actions: read", "pull-requests: write"):
        assert permission in comment and permission in example


# ---- cmake と MSVC を使う通し


def toolchain_missing() -> str:
    try:
        env = prepare.msvc_environment()
        prepare.find_resource_dir()
    except (prepare.PrepareError, OSError) as error:
        return str(error)
    if not all(shutil.which(name, path=env.get("PATH")) for name in ("cmake", "ninja")):
        return "cmake か ninja がありません"
    return ""


def test_end_to_end_with_cmake_and_pch(tmp_path):
    reason = toolchain_missing()
    if reason:
        pytest.skip(reason)
    repo = tmp_path / "repo"
    repo.mkdir()

    def commit(op, build_commit):
        write_files(repo, {
            "CMakeLists.txt": "cmake_minimum_required(VERSION 3.20)\nproject(demo CXX)\n"
                              "add_library(demo STATIC src/a.cpp src/b.cpp)\n"
                              "target_precompile_headers(demo PRIVATE src/pch.h <vector>)\n"
                              f'target_compile_definitions(demo PRIVATE [[BUILD_COMMIT="{build_commit}"]])\n',
            "src/pch.h": "#pragma once\n#include <string>\nconstexpr int LIMIT = 10;\n",
            "src/a.cpp": "int Judge(int x)\n{\n    std::vector<int> v;\n    std::string s = BUILD_COMMIT;\n"
                         f"    if (x {op} LIMIT)\n        return 1;\n    return 0;\n}}\n",
            "src/b.cpp": "int B() { return 1; }\n",
        })
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", op)

    git(repo, "init", "-q")
    commit(">=", "aaa")
    commit(">", "bbb")
    out = tmp_path / "out"
    code = ci.main(["--repo", str(repo), "--base", "HEAD~1", "--head", "HEAD", "--out", str(out),
                    "--work", str(tmp_path / "work"), "--target", "demo", "--ignore-define", "BUILD_COMMIT",
                    "--summary-file", str(tmp_path / "summary.md")])
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert code == 0
    assert report["warnings"] == [], report["warnings"]
    assert report["config_changes"] == []
    assert report["summary"]["changed"] == 1
    assert report["summary"]["units_ok"] == report["summary"]["units_total"] > 0


def test_end_to_end_generated_files_and_modules(tmp_path):
    """山括弧の PCH に入れた生成ヘッダー、生成ソース、C++20 のモジュール走査。"""
    reason = toolchain_missing()
    if reason:
        pytest.skip(reason)
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    for value, op in (("0", ">"), ("1", ">=")):
        write_files(repo, {
            "CMakeLists.txt": "cmake_minimum_required(VERSION 3.20)\ncmake_policy(VERSION 3.20...3.31)\n"
                              "project(demo CXX)\nset(CMAKE_CXX_STANDARD 20)\n"
                              "configure_file(cfg.h.in cfg/app_cfg.h)\nconfigure_file(g.cpp.in g.cpp)\n"
                              "add_library(demo STATIC a.cpp ${CMAKE_BINARY_DIR}/g.cpp)\n"
                              "target_include_directories(demo PRIVATE ${CMAKE_BINARY_DIR}/cfg)\n"
                              "target_precompile_headers(demo PRIVATE <app_cfg.h>)\n",
            "cfg.h.in": f"#define FEATURE {value}\n",
            "g.cpp.in": f"int G(int x) {{ if (x {op} 1) return 1; return 0; }}\n",
            "a.cpp": "int A(int x) {\n#if FEATURE\n    if (x > 1) return 2;\n#endif\n    return 0;\n}\n",
        })
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", value)
    out = tmp_path / "out"
    assert ci.main(["--repo", str(repo), "--base", "HEAD~1", "--head", "HEAD", "--out", str(out),
                    "--work", str(tmp_path / "work"), "--summary-file", str(tmp_path / "summary.md")]) == 0
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert sorted(f["short_name"] for f in report["functions"]) == ["A", "G"], report["warnings"]
    assert report["summary"]["units_ok"] == report["summary"]["units_total"] == 2


@pytest.mark.parametrize("header", ["DirectXMath.h", "DirectXCollision.h", "DirectXPackedVector.h"])
def test_end_to_end_msvc_only_code(tmp_path, header):
    """MSVC だけで通る書き方。XMVECTOR のメンバーと演算子、関数の __cpuid、Clang にしかない cpuid.h。"""
    reason = toolchain_missing()
    if reason:
        pytest.skip(reason)
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    for limit in ("1", "2"):
        write_files(repo, {
            "CMakeLists.txt": "cmake_minimum_required(VERSION 3.20)\nproject(demo CXX)\nset(CMAKE_CXX_STANDARD 20)\n"
                              "add_library(demo STATIC a.cpp b.cpp)\n"
                              f"target_precompile_headers(demo PRIVATE <{header}>)\n",
            "a.cpp": "#include <DirectXMath.h>\n#include <intrin.h>\n#include <vector>\nusing namespace DirectX;\n"
                     "float A(XMVECTOR a, XMVECTOR b) {\n    int regs[4];\n    __cpuid(regs, 0);\n"
                     "    XMVECTOR c = -a + b * 2.0f;\n"
                     f"    if (c.m128_f32[0] > {limit}.0f) return c.m128_f32[1];\n    return 0.0f;\n}}\n"
                     "#ifndef __clang__\n#error 標準ライブラリに必要なので、外したままにしない\n#endif\n",
            "b.cpp": "#include <cpuid.h>\nint B() { return 1; }\n",
        })
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", limit)
    out = tmp_path / "out"
    assert ci.main(["--repo", str(repo), "--base", "HEAD~1", "--head", "HEAD", "--out", str(out),
                    "--work", str(tmp_path / "work"), "--summary-file", str(tmp_path / "summary.md")]) == 0
    report = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert report["warnings"] == [], report["warnings"]
    assert [f["short_name"] for f in report["functions"]] == ["A"]
    assert report["config_changes"] == []
