"""起動側。アダプタを組み立て、核を呼び、成果物を書く。"""

from __future__ import annotations

import argparse
import importlib
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .adapters.git_source import GitError, GitSource
from .adapters.process_analyzer import ProcessAnalyzer
from .core.compare import AdapterRun, build_report
from .core.context import add_context
from .core.facts import FactsError, parse_extract, parse_plan
from .core.ports import AnalyzerError, ReportWriter
from .core.select import select, supported
from .report.json_file import JsonFileWriter, read_report
from .report.summary_md import SummaryWriter

EXIT_OK = 0
EXIT_ANALYSIS = 2
EXIT_OUTPUT = 3

DEFAULT_ADAPTER = "behavioral_diff.adapters.cpp_clang"
# plan が失敗すると申告を読めないので、アダプタごとの拡張子を固定の表でも持つ
ADAPTER_EXTENSIONS = {
    DEFAULT_ADAPTER: (".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".inl"),
}
SOURCE_EXTENSIONS = frozenset("""
.c .cc .cpp .cxx .h .hh .hpp .hxx .inl .ixx .cppm .m .mm .cs .fs .vb .py .js .jsx .mjs .cjs .ts .tsx .vue
.java .kt .kts .scala .rs .go .swift .rb .php .lua .dart .zig .sql .sh .ps1 .bat .asm .s .r .jl .ex .exs
.hlsl .hlsli .glsl .vert .frag .shader .cginc .compute .usf .ush .fx .fxh .metal .wgsl
""".split())


def _log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


class _Timer:
    def __init__(self, name: str):
        self.name = name

    def __enter__(self):
        self.start = time.perf_counter()

    def __exit__(self, *exc):
        _log(f"[時間] {self.name}: {time.perf_counter() - self.start:.2f}秒")


def _both(calls: dict) -> tuple[dict, dict]:
    """新旧を並列に呼ぶ。戻り値は (版 -> 結果, 版 -> 失敗の理由)。"""
    results, errors = {}, {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {side: pool.submit(call) for side, call in calls.items()}
        for side, future in futures.items():
            try:
                results[side] = future.result()
            except (AnalyzerError, FactsError) as error:
                errors[side] = str(error)
                _log(f"[警告] {side}: {error}")
    return results, errors


def _analyze(args, analyzer, changed) -> AdapterRun:
    roots = {"before": args.before, "after": args.after}
    settings = {"before": args.before_settings, "after": args.after_settings}

    with _Timer("plan"):
        plans, errors = _both({side: (lambda s=side: parse_plan(analyzer.plan(roots[s], settings[s])))
                               for side in roots})

    extensions = frozenset(e for plan in plans.values() for e in plan.extensions)
    extensions = extensions or frozenset(ADAPTER_EXTENSIONS.get(args.adapter, ()))
    with _Timer("選択"):
        selection = select(plans.get("before"), plans.get("after"), changed, extensions)
    files = {
        "before": sorted(f.old_path for f in changed if supported(f.old_path, extensions)),
        "after": sorted(f.new_path for f in changed if supported(f.new_path, extensions)),
    }
    units = {"before": selection.before_units, "after": selection.after_units}
    _log(f"[情報] 解析単位: 変更前 {len(units['before'])} / 変更後 {len(units['after'])}")

    def extract(side: str):
        raw = analyzer.extract(roots[side], settings[side], units[side], files[side], args.jobs)
        return parse_extract(raw, plans[side])

    with _Timer("extract"):
        extracts, extract_errors = _both({side: (lambda s=side: extract(s))
                                          for side in plans if units[side]})
    errors.update(extract_errors)
    return AdapterRun(
        extensions=extensions, selection=selection,
        plan_before=plans.get("before"), plan_after=plans.get("after"),
        extract_before=extracts.get("before"), extract_after=extracts.get("after"),
        error_before=errors.get("before"), error_after=errors.get("after"))


def _after_all_failed(run: AdapterRun, changed) -> bool:
    if run.plan_after is None:
        return any(supported(f.path, run.extensions) for f in changed)
    selected = run.selection.after_units
    if not selected:
        return False
    if run.extract_after is None:
        return True
    return all(u not in run.extract_after.units or run.extract_after.units[u].status != "ok" for u in selected)


def _write_html(report: dict, out_dir: Path) -> None:
    """HTML は必須の成果物ではないので、失敗しても警告にとどめる。"""
    try:
        module = importlib.import_module("behavioral_diff.report.html")
        write_html = getattr(module, "write_html")
    except Exception as error:  # 未実装や読み込みの失敗
        _log(f"[警告] HTML は出力しません: {type(error).__name__}: {error}")
        return
    try:
        write_html(report, out_dir / "index.html")
    except Exception as error:
        _log(f"[警告] index.html を作れませんでした: {type(error).__name__}: {error}")


def _write(report: dict, out_dir: Path, writers: list[ReportWriter]) -> bool:
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        for writer in writers:
            writer.write(report, out_dir)
    except Exception as error:
        _log(f"[エラー] 成果物を作れません: {type(error).__name__}: {error}")
        return False
    _write_html(report, out_dir)
    return True


def _remove_stale(out_dir: Path, names) -> None:
    """前回の成果物が今回の結果に見えないようにする。"""
    for name in names:
        (out_dir / name).unlink(missing_ok=True)


def _compare(args) -> int:
    source = GitSource()
    try:
        _remove_stale(args.out, ("report.json", "summary.md", "index.html"))
    except OSError as error:
        _log(f"[エラー] 出力先を準備できません: {error}")
        return EXIT_OUTPUT
    try:
        with _Timer("Git差分"):
            before_sha = source.head_sha(args.before)
            after_sha = source.head_sha(args.after)
            changed = source.changed_files(args.after, before_sha, after_sha)
    except GitError as error:
        _log(f"[エラー] 比較基準を確定できません: {error}")
        return EXIT_ANALYSIS

    analyzer = ProcessAnalyzer(args.adapter, timeout=args.timeout)
    run = _analyze(args, analyzer, changed)
    hidden: dict = {}
    with _Timer("比較"):
        comparison = {"before": before_sha, "after": after_sha, "before_label": args.before_label,
                      "after_label": args.after_label, "repo_url": args.repo_url}
        report = build_report([run], changed, comparison, args.title, SOURCE_EXTENSIONS, hidden)
    roots = {"before": args.before, "after": args.after}
    settings = {"before": args.before_settings, "after": args.after_settings}
    with _Timer("context"):
        add_context(report, hidden, lambda side, request: analyzer.context(roots[side], settings[side], request))
    with _Timer("出力"):
        if not _write(report, args.out, [JsonFileWriter(), SummaryWriter()]):
            return EXIT_OUTPUT
    if _after_all_failed(run, changed):
        _log("[エラー] 変更後の対象をすべて解析できませんでした")
        return EXIT_ANALYSIS
    return EXIT_OK


def _render(args) -> int:
    try:
        report = read_report(args.report)
        _remove_stale(args.out, ("summary.md", "index.html"))
    except (OSError, ValueError) as error:
        _log(f"[エラー] {error}")
        return EXIT_OUTPUT
    return EXIT_OK if _write(report, args.out, [SummaryWriter()]) else EXIT_OUTPUT


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="behavioral_diff", description="PRで変わったコード構造を示す")
    commands = parser.add_subparsers(dest="command", required=True)
    compare = commands.add_parser("compare", help="2つの作業ツリーを比べる")
    compare.add_argument("--before", type=Path, required=True)
    compare.add_argument("--after", type=Path, required=True)
    compare.add_argument("--out", type=Path, required=True)
    compare.add_argument("--before-settings", type=Path, required=True)
    compare.add_argument("--after-settings", type=Path, required=True)
    compare.add_argument("--adapter", default=DEFAULT_ADAPTER)
    compare.add_argument("--title", default="Behavioral Diff")
    compare.add_argument("--before-label", default="")
    compare.add_argument("--after-label", default="")
    compare.add_argument("--repo-url")
    compare.add_argument("--jobs", type=int)
    compare.add_argument("--timeout", type=float, default=1800, help="アダプタ1回の制限時間（秒）")
    render = commands.add_parser("render", help="report.json から要約と HTML を作り直す")
    render.add_argument("--report", type=Path, required=True)
    render.add_argument("--out", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = _parser().parse_args(argv)
    return _compare(args) if args.command == "compare" else _render(args)
