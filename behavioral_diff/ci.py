"""CI の本体。merge-base と head の作業ツリーを作り、準備して比べる。手元でも同じように使える。

引数を省くと環境変数（BEHAVIORAL_DIFF_*）を読む。Action は PR 由来の文字列をシェルに通さず、こちらで渡す。
"""

from __future__ import annotations

import argparse
import os
import sys
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import cli
from .adapters.cpp_clang import prepare
from .adapters.git_source import GitError, GitSource
from .report.summary_md import escape

ENV_PREFIX = "BEHAVIORAL_DIFF_"
SUMMARY_LIMIT = 1_000_000  # GitHub の上限は 1 ステップ 1MiB
TRUNCATED = "**長いため途中まで表示しています。全体は成果物の HTML（index.html）を参照してください。**"
ARTIFACTS = ("report.json", "summary.md", "index.html")


class CiError(Exception):
    pass


def _log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def truncate_summary(text: str, limit: int = SUMMARY_LIMIT) -> str:
    """UTF-8 で limit バイトに収める。行の切れ目で切り、閉じていないタグを閉じて、切ったことを書く。"""
    data = text.encode("utf-8", "replace")
    if len(data) <= limit:
        return text
    reserve = len(f"\n</pre>\n</details>\n\n{TRUNCATED}\n".encode("utf-8"))
    kept = data[:max(0, limit - reserve)]
    lines = kept[:kept.rfind(b"\n") + 1].decode("utf-8").splitlines()
    closers = [f"</{tag}>" for tag in ("pre", "details") if lines.count(f"<{tag}>") > lines.count(f"</{tag}>")]
    return "\n".join([*lines, *closers, "", TRUNCATED]) + "\n"


def _append_summary(path: Path | None, text: str) -> None:
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(truncate_summary(text))
    except OSError as error:
        _log(f"[警告] ジョブ要約を書けません: {error}")


def _failure_summary(args, reason: str) -> None:
    _append_summary(args.summary_file,
                    f"## {escape(args.title)}\n\n**比較できませんでした。** {escape(reason[:1000])}\n")


def _no_history(error: GitError) -> str:
    return f"履歴が足りないため、比較基準を確定できません。checkout の fetch-depth: 0 を確認してください（{error}）"


def _merge_base(source: GitSource, repo: Path, base: str, head: str) -> tuple[str, str]:
    try:
        base_sha = source.commit_sha(repo, base)
    except GitError as error:
        if not base.endswith("^1"):
            raise CiError(_no_history(error)) from error
        raise CiError("マージコミットかその親がないため、比較基準を確定できません。actions/checkout は ref を指定せず "
                      f"fetch-depth: 0 にするか、base を指定してください（{error}）") from error
    try:
        head_sha = source.commit_sha(repo, head)
        return source.merge_base(repo, base_sha, head_sha), head_sha
    except GitError as error:
        raise CiError(_no_history(error)) from error


def _prepare_side(args, tree: Path, out: Path, after: bool) -> tuple[Path, bool]:
    """失敗しても比較は続ける。理由は settings.json に入れてアダプタに伝える。"""
    try:
        # 指定のターゲットが変更前にだけないのは、新しいターゲットのこともあるので警告にする
        return prepare.prepare(tree, out, args.resource_dir, args.cmake_arg, args.target, args.ignore_define,
                               args.toolset, require_targets=after), True
    except Exception as error:
        reason = str(error) if isinstance(error, prepare.PrepareError) else f"{type(error).__name__}: {error}"
        _log(f"[警告] {tree.name} の準備に失敗しました: {reason}")
        out.mkdir(parents=True, exist_ok=True)
        settings = out / "settings.json"
        prepare.write_json(settings, {"error": reason})
        return settings, False


def _run(args) -> int:
    source = GitSource()
    repo, work, out = args.repo.resolve(), args.work.resolve(), args.out.resolve()
    for name in ARTIFACTS:  # 途中で失敗しても、前回の成果物が残らないようにする
        (out / name).unlink(missing_ok=True)
    if not args.base or not args.head:  # pull_request 以外のイベントでは Action の既定が空になる
        raise CiError("base と head の指定がありません。pull_request 以外で動かす場合は入力で指定してください")
    before_sha, head_sha = _merge_base(source, repo, args.base, args.head)

    trees = {side: work / side for side in ("before", "after")}
    existing = [str(path) for path in trees.values() if os.path.lexists(path)]
    if existing:
        raise CiError(f"作業フォルダがすでにあります。消すか、別の --work を指定してください: {', '.join(existing)}")
    created = []
    try:
        work.mkdir(parents=True, exist_ok=True)
        for side, commit in (("before", before_sha), ("after", head_sha)):
            source.add_worktree(repo, trees[side], commit)
            created.append(trees[side])
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = {side: pool.submit(_prepare_side, args, tree, work / "prepare" / side, side == "after")
                       for side, tree in trees.items()}
            results = {side: future.result() for side, future in futures.items()}
        settings = {side: path for side, (path, _) in results.items()}

        command = ["compare", "--before", str(trees["before"]), "--after", str(trees["after"]), "--out", str(out),
                   "--before-settings", str(settings["before"]), "--after-settings", str(settings["after"]),
                   f"--title={args.title}", f"--before-label=共通祖先 {before_sha[:10]}",
                   f"--after-label=head {head_sha[:10]}"]
        if args.repo_url:
            command.append(f"--repo-url={args.repo_url}")
        if args.jobs:
            command.append(f"--jobs={args.jobs}")
        code = cli.main(command)
        # C++ の変更がなくても、変更後を準備できないのは失敗にする
        if code == cli.EXIT_OK and not results["after"][1]:
            _log("[エラー] 変更後の準備に失敗しました")
            code = cli.EXIT_ANALYSIS
    finally:
        if not args.keep:
            for path in created:
                try:
                    source.remove_worktree(repo, path)
                except GitError as error:
                    _log(f"[警告] 作業ツリーを片付けられません: {error}")

    summary = out / "summary.md"
    if summary.is_file():
        _append_summary(args.summary_file, summary.read_text(encoding="utf-8"))
    else:
        _failure_summary(args, f"終了値 {code}。詳しくは実行ログを確認してください")
    return code


def _parser() -> argparse.ArgumentParser:
    def env(name: str, default=None):
        return os.environ.get(ENV_PREFIX + name) or default

    def lines(name: str) -> list:
        return [line.strip() for line in env(name, "").splitlines() if line.strip()]

    parser = argparse.ArgumentParser(prog="python -m behavioral_diff.ci", description="C++ の PR を比べる")
    parser.add_argument("--repo", type=Path, default=env("REPO", "."))
    for name in ("base", "head"):
        parser.add_argument(f"--{name}", default=env(name.upper()))
    for name in ("out", "work"):
        parser.add_argument(f"--{name}", type=Path, default=env(name.upper()), required=not env(name.upper()))
    parser.add_argument("--title", default=env("TITLE", "Behavioral Diff"))
    parser.add_argument("--repo-url", default=env("REPO_URL"))
    parser.add_argument("--resource-dir", default=env("RESOURCE_DIR"))
    for option, name in (("--cmake-arg", "CMAKE_ARGS"), ("--target", "TARGETS"),
                         ("--ignore-define", "IGNORE_DEFINES")):
        parser.add_argument(option, action="append", help=f"省くと {ENV_PREFIX}{name}（1行1個）")
        parser.set_defaults(**{f"env_{option[2:].replace('-', '_')}": lines(name)})
    parser.add_argument("--toolset", default=env("TOOLSET", prepare.DEFAULT_TOOLSET))
    parser.add_argument("--jobs", type=int, default=env("JOBS"))
    parser.add_argument("--keep", action="store_true", help="作業ツリーを残す")
    parser.add_argument("--summary-file", type=Path, default=os.environ.get("GITHUB_STEP_SUMMARY") or None)
    return parser


def main(argv: list | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = _parser().parse_args(prepare.join_values(sys.argv[1:] if argv is None else argv))
    for name in ("cmake_arg", "target", "ignore_define"):
        if getattr(args, name) is None:
            setattr(args, name, getattr(args, f"env_{name}"))
    try:
        return _run(args)
    except Exception as error:
        if not isinstance(error, (CiError, GitError, OSError)):
            traceback.print_exc()
        _log(f"[エラー] {error}")
        _failure_summary(args, str(error))
        return cli.EXIT_ANALYSIS


if __name__ == "__main__":
    sys.exit(main())
