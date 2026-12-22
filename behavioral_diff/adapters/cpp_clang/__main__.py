import argparse
import json
import os
import sys
import traceback

from . import context, extract, project


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m behavioral_diff.adapters.cpp_clang")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "extract", "context"):
        p = sub.add_parser(name)
        p.add_argument("--root", required=True)
        p.add_argument("--settings", required=True)
        p.add_argument("--out", required=True)
        if name != "plan":
            p.add_argument("--request", required=True)
        if name == "extract":
            p.add_argument("--jobs", type=int, default=min(8, os.cpu_count() or 1))
    args = parser.parse_args(argv)
    # Workers change directory, so every path is made absolute first.
    out = os.path.abspath(args.out)
    request = None
    if args.command != "plan":
        with open(args.request, encoding="utf-8-sig") as f:
            request = json.load(f)
    if args.command == "context":  # ソースを読むだけなので、compile_commands も libclang も要らない
        project.read_settings(args.settings)
        result = context.run(args.root, request)
    else:
        proj = project.Project.load(args.root, args.settings)
        result = proj.plan() if args.command == "plan" else extract.run(proj, request, args.jobs)
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        json.dump(result, f, ensure_ascii=False, indent=1, sort_keys=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        sys.exit(1)
