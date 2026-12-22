"""言語解析ポートの実装。アダプタを別プロセスの Python モジュールとして呼ぶ。"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Sequence

from ..core.ports import AnalyzerError

MAX_OUTPUT_BYTES = 512 * 1024 * 1024
_PACKAGE_PARENT = Path(__file__).resolve().parents[2]


def _kill(process: subprocess.Popen) -> None:
    """起動したアダプタを、その子プロセスごと止める。"""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, timeout=30)
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except (OSError, subprocess.TimeoutExpired):
        pass
    process.kill()
    process.wait()


CONTEXT_TIMEOUT = 300


class ProcessAnalyzer:
    def __init__(self, module: str, timeout: float = 1800, max_output: int = MAX_OUTPUT_BYTES):
        self.module = module
        self.timeout = timeout
        self.max_output = max_output

    def plan(self, root: Path, settings: Path) -> object:
        return self._run("plan", root, settings, None, None)

    def extract(self, root: Path, settings: Path, units: Sequence[str], files: Sequence[str],
                jobs: int | None = None) -> object:
        return self._run("extract", root, settings, {"units": list(units), "files": list(files)}, jobs)

    def context(self, root: Path, settings: Path, request: dict) -> object:
        # 図の材料だけのために比較全体を長く待たせないように、制限時間は短くする
        return self._run("context", root, settings, request, None, min(CONTEXT_TIMEOUT, self.timeout))

    def _run(self, operation: str, root: Path, settings: Path, request: dict | None, jobs: int | None,
             timeout: float | None = None) -> object:
        with tempfile.TemporaryDirectory(prefix="behavioral-diff-", ignore_cleanup_errors=True) as temp:
            work = Path(temp)
            out = work / "out.json"
            command = [sys.executable, "-m", self.module, operation,
                       "--root", str(Path(root).resolve()), "--settings", str(Path(settings).resolve()),
                       "--out", str(out)]
            if request is not None:
                request_path = work / "request.json"
                request_path.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
                command += ["--request", str(request_path)]
            if jobs:
                command += ["--jobs", str(jobs)]
            env = dict(os.environ)
            env["PYTHONPATH"] = os.pathsep.join(
                p for p in (str(_PACKAGE_PARENT), env.get("PYTHONPATH")) if p)
            env["PYTHONUTF8"] = "1"
            self._wait(operation, command, env, work, out, timeout or self.timeout)
            try:
                if out.stat().st_size > self.max_output:
                    raise AnalyzerError(f"{operation}: 出力が上限を超えました")
                return json.loads(out.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError, RecursionError, MemoryError) as error:
                raise AnalyzerError(f"{operation}: 出力を読めません: {type(error).__name__}: {error}") from error

    def _wait(self, operation: str, command: list, env: dict, work: Path, out: Path, timeout: float) -> None:
        log = work / "log.txt"
        with open(log, "wb") as stream:
            try:
                # cwd を作業用フォルダにして、解析対象のファイルが import されないようにする
                process = subprocess.Popen(command, cwd=work, env=env, stdin=subprocess.DEVNULL,
                                           stdout=stream, stderr=stream, start_new_session=os.name != "nt")
            except OSError as error:
                raise AnalyzerError(f"{operation}: 起動できません: {error}") from error
            deadline = time.monotonic() + timeout
            try:
                while True:
                    try:
                        code = process.wait(timeout=0.05)
                        break
                    except subprocess.TimeoutExpired:
                        if time.monotonic() > deadline:
                            raise AnalyzerError(f"{operation}: {timeout:g}秒の時間切れ") from None
                        written = 0
                        for path in (out, log):
                            try:  # 書き込み中は、存在していても調べられないことがある
                                written = max(written, path.stat().st_size)
                            except OSError:
                                pass
                        if written > self.max_output:
                            raise AnalyzerError(f"{operation}: 出力が上限を超えました") from None
            finally:
                if process.poll() is None:
                    _kill(process)
        with open(log, "rb") as stream:
            stream.seek(max(0, log.stat().st_size - 4000))
            tail = stream.read().decode("utf-8", "replace").strip()
        if tail:
            print(tail, file=sys.stderr)
        if code != 0:
            last = tail.splitlines()[-1] if tail else ""
            raise AnalyzerError(f"{operation}: 終了値 {code} {last[:500]}")
