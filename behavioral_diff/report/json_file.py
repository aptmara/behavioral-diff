"""report.json の出力と読み込み。"""

from __future__ import annotations

import json
from pathlib import Path


class JsonFileWriter:
    def write(self, report: dict, out_dir: Path) -> Path:
        path = Path(out_dir) / "report.json"
        temp = path.with_name("report.json.tmp")
        temp.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        temp.replace(path)
        return path


def read_report(path: Path) -> dict:
    report = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(report, dict) or report.get("schema") != 1:
        raise ValueError("report.json の形式（schema 1）ではありません")
    return report
