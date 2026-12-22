"""CMake の作業ツリーから、C++アダプタの compile_commands.json と settings.json を作る。Windows/MSVC 前提。

使い方: python -m behavioral_diff.adapters.cpp_clang.prepare --tree 作業ツリー --out 出力先
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from collections import deque
from pathlib import Path

from .project import DIR_OPTIONS, INCLUDE_RE, Paths, split_command

# 作業ツリーの中に置く。新旧のパスが <root> にそろい、構成の差に見えないようにするため
BUILD_DIR = ".behavioral-diff"
DEFAULT_TOOLSET = "14.44"
# -nobuiltininc: __m128 などの型と __cpuid などの関数を、実際のビルドと同じ MSVC のヘッダーから読む
EXTRA_ARGS = ["-D_ALLOW_COMPILER_AND_STL_VERSION_MISMATCH", "-nobuiltininc"]
MSVC_HEADERS = str(Path(__file__).resolve().parent / "msvc_headers")  # システムのヘッダーの差し替え
PCH_SOURCES = ("cmake_pch.cxx", "cmake_pch.c")
PCH_HEADERS = ("cmake_pch.hxx", "cmake_pch.h")
PCH_OPTIONS = ("/Yu", "-Yu", "/Yc", "-Yc", "/Fp", "-Fp")
# cmake は PR のコードを実行する。後の手順に影響を与える値や認証情報は渡さない
BLOCKED_ENV = {"GITHUB_ENV", "GITHUB_PATH", "GITHUB_OUTPUT", "GITHUB_STATE", "GITHUB_STEP_SUMMARY", "GITHUB_TOKEN",
               "GH_TOKEN"}
BLOCKED_ENV_PREFIXES = ("ACTIONS_", "BEHAVIORAL_DIFF_")
MSVC_VERSION = re.compile(r"[\\/]VC[\\/]Tools[\\/]MSVC[\\/]([^\\/;]+)", re.I)


class PrepareError(Exception):
    pass


def find_resource_dir() -> str:
    """インストール済みの clang_tidy パッケージから、Clang の付属ヘッダーを探す（import はしない）。"""
    spec = importlib.util.find_spec("clang_tidy")
    for location in (spec.submodule_search_locations or []) if spec else []:
        folder = Path(location) / "data" / "lib" / "clang" / "18"
        if (folder / "include").is_dir():
            return str(folder)
    raise PrepareError("Clang 18 の付属ヘッダーがありません。requirements.txt を入れるか --resource-dir を指定してください")


def _visual_studios() -> list[str]:
    program_files = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    vswhere = os.path.join(program_files, "Microsoft Visual Studio", "Installer", "vswhere.exe")
    try:
        done = subprocess.run([vswhere, "-all", "-products", "*", "-property", "installationPath", "-utf8"],
                              capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise PrepareError(f"vswhere を実行できません: {error}") from error
    return [line.strip() for line in done.stdout.decode("utf-8", "replace").splitlines() if line.strip()]


def _has_toolset(env: dict, name: str, toolset: str) -> bool:
    return any(version.startswith(toolset) for version in MSVC_VERSION.findall(env.get(name, "")))


def msvc_environment(toolset: str = DEFAULT_TOOLSET) -> dict:
    """指定した版の MSVC が有効になる環境変数一式（名前は大文字）。"""
    if not re.fullmatch(r"\d+(\.\d+)*", toolset):  # cmd のコマンド行に埋め込むので、数字と点だけを通す
        raise PrepareError(f"toolset の指定が不正です: {toolset}")
    tried = []
    for root in _visual_studios():
        vcvars = os.path.join(root, "VC", "Auxiliary", "Build", "vcvars64.bat")
        if not os.path.isfile(vcvars):
            tried.append(f"{root}: vcvars64.bat がありません")
            continue
        try:
            done = subprocess.run(f'cmd /d /s /c ""{vcvars}" -vcvars_ver={toolset} >nul 2>&1 && set"',
                                  capture_output=True, encoding="oem", errors="replace", timeout=300)
        except (OSError, subprocess.TimeoutExpired) as error:
            tried.append(f"{root}: {error}")
            continue
        env = {name.upper(): value for name, sep, value in
               (line.partition("=") for line in done.stdout.splitlines()) if sep and name}
        if done.returncode == 0 and _has_toolset(env, "INCLUDE", toolset) and _has_toolset(env, "PATH", toolset):
            return env
        tried.append(f"{root}: この版を使えません（終了値 {done.returncode}）")
    detail = " / ".join(tried) or "Visual Studio が見つかりません"
    raise PrepareError(f"MSVC {toolset} が見つかりません。{detail}")


def configure(tree: Path, env: dict, cmake_args) -> Path:
    """cmake の設定だけを行う（ビルドはしない）。戻り値は compile_commands.json。"""
    env = {name: value for name, value in env.items()
           if name.upper() not in BLOCKED_ENV and not name.upper().startswith(BLOCKED_ENV_PREFIXES)}
    env["GIT_LFS_SKIP_SMUDGE"] = "1"
    cmake = shutil.which("cmake", path=env.get("PATH"))
    if not cmake:
        raise PrepareError("cmake が見つかりません")
    build = tree / BUILD_DIR
    command = [cmake, "-S", str(tree), "-B", str(build), "-G", "Ninja", "-DCMAKE_BUILD_TYPE=Release",
               "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON", "-DCMAKE_C_COMPILER=cl", "-DCMAKE_CXX_COMPILER=cl",
               # モジュールの走査の引数（@…modmap）はビルドしないと実体がない
               "-DCMAKE_CXX_SCAN_FOR_MODULES=OFF", *cmake_args]
    tail: deque = deque(maxlen=200)
    try:
        with subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, encoding="utf-8", errors="replace") as process:
            for line in process.stdout:
                sys.stderr.write(line)
                tail.append(line.strip())
    except OSError as error:
        raise PrepareError(f"cmake を起動できません: {error}") from error
    if process.returncode != 0:
        lines = [line for line in tail if line]
        start = next((i for i, line in enumerate(lines) if line.startswith("CMake Error")), max(0, len(lines) - 3))
        raise PrepareError(f"cmake の設定に失敗しました（終了値 {process.returncode}） "
                           + " ".join(lines[start:start + 4])[:300])
    database = build / "compile_commands.json"
    if not database.is_file():
        raise PrepareError("compile_commands.json ができませんでした")
    return database


def _option_value(argv: list, i: int, prefixes: tuple) -> tuple[str | None, int]:
    """argv[i] が指定のオプションなら (値, 使った引数の数)。違えば (None, 1)。"""
    prefix = next((p for p in prefixes if argv[i].startswith(p)), None)
    if prefix is None:
        return None, 1
    if len(argv[i]) > len(prefix):
        return argv[i][len(prefix):], 1
    return (argv[i + 1], 2) if i + 1 < len(argv) else (None, 1)


def _include_dirs(argv: list, directory: str) -> list[str]:
    """単位の探索フォルダ。/I を先に、システム扱いのものを後にする。"""
    user, system, i = [], [], 0
    while i < len(argv):
        option = next((o for o in DIR_OPTIONS if argv[i].startswith(o)), None)
        value, used = _option_value(argv, i, (option,)) if option else (None, 1)
        if value:
            (user if option in ("/I", "-I") else system).append(os.path.join(directory, value))
        i += used
    return user + system


def _pch_includes(header: str, dirs: list) -> list[str]:
    """CMake が生成した PCH ヘッダーを、それが読むヘッダーごとの /FI にする。
    生成ヘッダーは絶対パスを含み、新旧で内容が違ってしまう。
    /FI は探索せずに入力を追えるよう、見つかったものは絶対パスにする。"""
    try:
        with open(header, "rb") as f:
            data = f.read()
    except OSError as error:
        raise PrepareError(f"PCH の生成ヘッダーを読めません: {error}") from error
    result = []
    for m in INCLUDE_RE.finditer(data):
        name = m[2].decode("utf-8", "replace")
        if not os.path.isabs(name):
            folders = ([os.path.dirname(header)] if m[1] == b'"' else []) + dirs
            candidates = (os.path.normpath(os.path.join(folder, name)) for folder in folders)
            name = next((path for path in candidates if os.path.isfile(path)), name)
        result.append("/FI" + name)
    return result


def _fixed_define(definition: str, ignored: set) -> str:
    name, sep, value = definition.partition("=")
    if not sep or name not in ignored:
        return definition
    return name + ('="ignored"' if value.startswith('"') else "=0")


def _rewrite(argv: list, directory: str, ignored: set, include_dirs: list) -> list:
    dirs = _include_dirs(argv, directory) + include_dirs
    result, i = [], 0
    while i < len(argv):
        arg = argv[i]
        if arg.startswith(PCH_OPTIONS) or (arg.startswith("@") and arg.strip('"').lower().endswith(".modmap")):
            i += 1
            continue
        value, used = _option_value(argv, i, ("/FI", "-FI"))
        if value is not None and os.path.basename(value).lower() in PCH_HEADERS:
            result += _pch_includes(os.path.normpath(os.path.join(directory, value)), dirs)
            i += used
            continue
        value, used = _option_value(argv, i, ("/D", "-D"))
        if value is not None:
            fixed = _fixed_define(value, ignored)
            result += [arg, fixed] if used == 2 else [arg[:2] + fixed]
            i += used
            continue
        result.append(arg)
        i += 1
    return result


def convert(entries: list, tree: Path, targets=(), ignore_defines=(), include_dirs=(),
            require_targets: bool = True) -> tuple[list, list[str]]:
    """compile_commands.json の項目を、解析用に絞って直す。戻り値は (項目, 解析しないものの説明)。"""
    paths = Paths(tree)
    result, found, outside = [], set(), []
    for entry in entries:
        directory = entry.get("directory") or paths.root
        path = os.path.normpath(os.path.join(directory, entry["file"]))
        if os.path.basename(path).lower() in PCH_SOURCES:
            continue
        argv = entry.get("arguments") or split_command(entry.get("command", ""))
        output = entry.get("output") or next((a[3:] for a in argv if a.startswith(("/Fo", "-Fo"))), "")
        if targets:
            matched = set(re.findall(r"(?:^|/)CMakeFiles/([^/]+)\.dir(?=/)", output.replace("\\", "/"))) & set(targets)
            if not matched:
                continue
            found |= matched
        rel = paths.rel(path)
        if rel is None:
            outside.append(path)
            continue
        # ビルド先に取得した依存先は対象にしない。生成されたソースは残す
        if [part.lower() for part in rel.split("/")[:2]] == [BUILD_DIR, "_deps"]:
            continue
        result.append({"directory": directory, "file": path, "output": output,
                       "arguments": _rewrite(argv, directory, set(ignore_defines), list(include_dirs))})
    notes = []
    missing = [name for name in targets if name not in found]
    if missing:
        message = f"指定したターゲットの翻訳単位がありません: {', '.join(missing)}"
        if require_targets or not result:
            raise PrepareError(message)
        notes.append(message)
    if outside:
        listed = sorted(set(outside))
        notes.append(f"作業ツリー外のソース {len(listed)}件は解析していません: {', '.join(listed[:20])}")
    if not result:
        raise PrepareError("解析対象の翻訳単位がありません")
    return result, notes


def write_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding="utf-8")


def prepare(tree, out, resource_dir=None, cmake_args=(), targets=(), ignore_defines=(),
            toolset=DEFAULT_TOOLSET, require_targets: bool = True) -> Path:
    """戻り値は settings.json。失敗は PrepareError。"""
    tree, out = Path(tree).resolve(), Path(out).resolve()
    resource_dir = str(Path(resource_dir).resolve()) if resource_dir else find_resource_dir()
    env = msvc_environment(toolset)
    database = configure(tree, env, cmake_args)
    system = list(dict.fromkeys(os.path.normpath(i) for i in env["INCLUDE"].split(";") if i))
    # Clang の付属ヘッダーは、MSVC にないもの（cpuid.h など）のために最後に探す
    system = [MSVC_HEADERS, *system, os.path.join(resource_dir, "include")]
    entries, notes = convert(json.loads(database.read_text(encoding="utf-8-sig")), tree, targets, ignore_defines,
                             system, require_targets)
    for note in notes:
        print(f"[警告] {tree.name}: {note}", file=sys.stderr, flush=True)
    out.mkdir(parents=True, exist_ok=True)
    write_json(out / "compile_commands.json", entries)
    write_json(out / "settings.json",
                {"compile_commands": str(out / "compile_commands.json"), "resource_dir": resource_dir,
                 "system_includes": system, "extra_args": EXTRA_ARGS, "notes": notes})
    print(f"[情報] {tree.name}: {len(entries)} 件の翻訳単位", file=sys.stderr, flush=True)
    return out / "settings.json"


def join_values(argv: list, options=("--cmake-arg",)) -> list:
    """`--cmake-arg -DX=1` を argparse が読める `--cmake-arg=-DX=1` にする。"""
    result, items = [], iter(argv)
    for arg in items:
        if arg in options:
            value = next(items, None)
            result.append(arg if value is None else f"{arg}={value}")
        else:
            result.append(arg)
    return result


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m behavioral_diff.adapters.cpp_clang.prepare")
    parser.add_argument("--tree", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--resource-dir")
    parser.add_argument("--cmake-arg", action="append", default=[])
    parser.add_argument("--target", action="append", default=[])
    parser.add_argument("--ignore-define", action="append", default=[])
    parser.add_argument("--toolset", default=DEFAULT_TOOLSET)
    args = parser.parse_args(join_values(sys.argv[1:] if argv is None else argv))
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(errors="replace")
    try:
        prepare(args.tree, args.out, args.resource_dir, args.cmake_arg, args.target, args.ignore_define,
                args.toolset)
    except (PrepareError, OSError, ValueError) as error:
        print(f"[エラー] {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
