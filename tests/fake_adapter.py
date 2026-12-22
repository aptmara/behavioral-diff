"""contracts.md のコマンドに応える偽アダプタ。C++ は解析せず、--settings の JSON に書かれた事実を返す。"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=["plan", "extract", "context"])
    for name in ("--root", "--settings", "--out"):
        parser.add_argument(name, type=Path, required=True)
    parser.add_argument("--request", type=Path)
    parser.add_argument("--jobs", type=int)
    args = parser.parse_args()
    spec = json.loads(args.settings.read_text(encoding="utf-8"))

    fault = spec.get("fault", {}).get(args.operation)
    if fault == "crash":
        print("偽アダプタの異常終了", file=sys.stderr)
        return 7
    if fault == "bad_json":
        args.out.write_text("{", encoding="utf-8")
        return 0
    if fault == "sleep":
        time.sleep(30)

    units = [u for u in spec["units"] if (args.root / u["key"]).exists()]
    ids = {u["key"] + "|" + u.get("config", "K1"): f"U{i + 1}" for i, u in enumerate(units)}
    configs = spec.get("configs", {"K1": "identity-1"})
    head = {
        "facts_schema": 1,
        "adapter": {"name": "fake", "version": "0.1.0", "language": spec.get("language", "C++")},
        "capabilities": spec.get("capabilities",
                                 ["statements", "paths", "typed_comparisons", "state_accesses", "context"]),
        "labels": {"state": "メンバ変数"},
        "configs": [{"id": k, "identity": v, "fields": {"name": v}} for k, v in configs.items()],
    }

    def unit_id(u):
        return ids[u["key"] + "|" + u.get("config", "K1")]

    if args.operation == "context":  # 要求は before / after の作業ツリーごとに来る
        empty = {"functions": {}, "outer": {}, "types": {}, "present": []}
        args.out.write_text(json.dumps(spec.get("context", empty), ensure_ascii=False), encoding="utf-8")
        return 0
    if args.operation == "plan":
        head["extensions"] = spec.get("extensions", [".cpp", ".h"])
        head["units"] = [{
            "id": unit_id(u), "key": u["key"], "config": u.get("config", "K1"),
            "inputs": {p: hashlib.sha256((args.root / p).read_bytes()).hexdigest()
                       for p in u["inputs"] if (args.root / p).exists()},
            "unresolved_inputs": [],
        } for u in units]
    else:
        request = json.loads(args.request.read_text(encoding="utf-8"))
        head.update(units=[], files=[], functions=[], declarations=[])
        for u in units:
            if unit_id(u) not in request["units"]:
                continue
            status = u.get("status", "ok")
            diagnostics = [] if status == "ok" else [{"path": u["key"], "line": 1, "message": "missing.h がありません"}]
            head["units"].append({"id": unit_id(u), "key": u["key"], "config": u.get("config", "K1"),
                                  "status": status, "diagnostics": diagnostics})
            if status != "ok":
                continue
            wanted = set(request["files"]) | {u["key"]}
            for path in u["inputs"]:
                if path in wanted and (args.root / path).exists():
                    head["files"].append({"path": path, "unit": unit_id(u),
                                          "outside_shape": spec.get("outside", {}).get(path, "same")})
            for function in spec.get("functions", []):
                path = function["range"]["path"]
                if path in wanted and path in u["inputs"] and u.get("config", "K1") in function.get("in", configs):
                    head["functions"].append({**{k: v for k, v in function.items() if k != "in"}, "unit": unit_id(u)})
    args.out.write_text(json.dumps(head, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
