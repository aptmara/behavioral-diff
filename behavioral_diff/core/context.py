"""変更を単位に分け、版ごとのアダプタの context 操作で、図に使う事実を report に加える。"""

from __future__ import annotations

import re
from collections import deque
from typing import Callable

from .ports import AnalyzerError

SIDES = ("before", "after")


def units(flow: list) -> list[dict]:
    """並んだ追加・削除・変更の節のひとかたまり。before・after は flow の子の添字の列（経路）。

    描画側も同じ関数で作り直して context.units と突き合わせるので、信頼できない flow でも線形で終わらせる。
    """
    out: list = []

    def walk(entries: list, prefix: list) -> None:
        run: list = []  # (経路, 節, 手前にある変わらない文の数)

        def flush() -> None:
            removed = [item for item in run if item[1]["op"] == "removed"]
            added = [item for item in run if item[1]["op"] == "added"]
            paired = _pairs(removed, added)
            used = set()
            for old, new, moved in paired:
                used.update((id(old[1]), id(new[1])))
                out.append({"kind": "order" if moved else "same", "before": [old[0]], "after": [new[0]]})
            removed, added = ([item for item in items if id(item[1]) not in used] for items in (removed, added))
            for side, items in (("after", added), ("before", removed)):
                kept = []
                for item in items:  # 途中で終わる条件は、それだけで1か所
                    children = [c for c in item[1].get("children") or [] if c["op"] != "fold"]
                    if (item[1]["kind"] == "condition" and len(children) == 1 and children[0]["kind"] == "exit"
                            and not children[0].get("children")):
                        out.append({"kind": "guard", "before": [], "after": [], side: [item[0]]})
                    else:
                        kept.append(item)
                items[:] = kept
            if removed or added:
                kind = "edit" if removed and added else "added" if added else "removed"
                out.append({"kind": kind, "before": [item[0] for item in removed],
                            "after": [item[0] for item in added]})
            run.clear()

        unchanged = 0
        for index, n in entries:
            path = [*prefix, index]
            if n["op"] == "fold":
                unchanged += 1
                continue
            if n["op"] in ("added", "removed") and not n.get("moved"):
                run.append((path, n, unchanged))
                continue
            if n["op"] == "same" and not n.get("moved"):
                unchanged += 1
            if n["op"] == "changed":
                flush()
                old, new = _text(n, "before"), _text(n, "after")
                same = old == new and not _cut_off(new)  # 省略された文は、後半が違うかもしれない
                out.append({"kind": "same" if same else "edit", "before": [path], "after": [path]})
            children = list(enumerate(n.get("children") or []))
            slots: dict = {}
            for i, child in children:
                slots.setdefault(child.get("slot"), []).append((i, child))
            for found in slots.values():
                walk(found, path)
        flush()

    walk(list(enumerate(flow)), [])
    return out


def _cut_off(text: str) -> bool:
    """省略された文か。後半が違うかもしれないので、表示が同じでも同じとは言わない。"""
    return text.endswith("…")


def _pairs(removed: list, added: list) -> list:
    """同じ文が消えて増えた組 (旧, 新, 順序が変わったか)。

    間に変わらない文があるか、ほかの組と前後が入れ替わっていれば、順序の変更とみなす。
    """
    waiting: dict = {}
    for position, item in enumerate(added):
        text = _text(item[1], "after")
        if not item[1].get("children") and not _cut_off(text):
            waiting.setdefault(text, deque()).append((position, item))
    found = []
    for old in removed:
        queue = waiting.get(_text(old[1], "before"))
        if queue and not old[1].get("children"):
            found.append((old, *queue.popleft()))
    later = [len(added)] * (len(found) + 1)
    for i in range(len(found) - 1, -1, -1):
        later[i] = min(later[i + 1], found[i][1])
    out, earlier = [], -1
    for i, (old, position, new) in enumerate(found):
        out.append((old, new, old[2] != new[2] or earlier > position or later[i + 1] < position))
        earlier = max(earlier, position)
    return out


def flat(nodes: list):
    for n in nodes:
        if n["op"] != "fold":
            yield n
            yield from flat(n.get("children") or [])


def _text(n: dict, side: str) -> str:
    return " ".join((n.get(side) or n.get("after") or n.get("before"))["text"].split())


def node_at(flow: list, path: list) -> dict:
    n = flow[path[0]]
    for index in path[1:]:
        n = n["children"][index]
    return n


def _scope_name(function: dict) -> tuple[str, str]:
    """short_name（クラス::関数）を分ける。テンプレート引数の中の :: は区切りにしない。"""
    name, depth = function["short_name"], 0
    for i in range(len(name) - 1, 0, -1):
        depth += {">": 1, ")": 1, "<": -1, "(": -1}.get(name[i], 0)
        if depth == 0 and name[i - 1:i + 1] == "::":
            return name[:i - 1], name[i + 1:]
    return "", name


class Plan:
    """単位の一覧と、版ごとの要求。"""

    def __init__(self, functions: list, hidden: dict):
        self.units: list = []
        self.requests = {side: {"functions": [], "names": [], "types": []} for side in SIDES}
        names: set = set()
        returns: set = set()
        for function in functions:
            found = []
            if function["match"] not in ("added", "removed"):
                for unit in units(function["flow"]):
                    unit = {"id": f"U{len(self.units) + 1}", "function": function["id"], **unit}
                    self.units.append(unit)
                    found.append(unit)
            if function["match"] in ("added", "removed"):
                names.add(re.split(r"\W+", _scope_name(function)[1].split("(")[0])[-1])
            if function["match"] == "added":
                returns.update(re.findall(r"\w+", function.get("after_returns") or ""))
            self._add(function, found, hidden, names)
        for request in self.requests.values():
            request["names"] = sorted(names)
        self.requests["after"]["types"] = sorted(returns)

    def _add(self, function: dict, found: list, hidden: dict, names: set) -> None:
        scope, name = _scope_name(function)
        for side in SIDES:
            where = function[side]
            if where is None:
                continue
            changes = []
            for unit in found:
                nodes = list(flat([node_at(function["flow"], p) for p in unit[side]]))
                present = [n for n in nodes if n.get(side)]
                names.update(w for n in present for w in re.findall(r"\w+", n[side]["text"]) if len(w) > 3)
                entry = {"id": unit["id"], "lines": [n[side]["line"] for n in present],
                         "statements": [{"line": n[side]["line"], "kind": n["kind"], "text": n[side]["text"]}
                                        for n in present],
                         "replaced": bool(unit["before"] and unit["after"])}
                if side == "after" and unit["before"] and not unit["after"]:  # 削除だけ: 無効な部分に残るかを調べる
                    old = flat([node_at(function["flow"], p) for p in unit["before"]])
                    entry["removed"] = [{"kind": n["kind"], "text": n["before"]["text"]}
                                        for n in old if n.get("before") and not n.get("moved")]
                if entry["lines"] or entry.get("removed"):
                    changes.append(entry)
            item = {"id": function["id"], "scope": scope, "name": name, "path": where["path"],
                    "start": where["start"], "end": where["end"], "changes": changes}
            if side == "after" and hidden.get(function["id"]):
                item["inactive"] = hidden[function["id"]]
            self.requests[side]["functions"].append(item)


def _check(output) -> dict:
    """アダプタの出力の大枠だけを確かめる。項目の中身は、描く側が確かめる。"""
    if not (isinstance(output, dict) and all(isinstance(output.get(k), dict) for k in ("functions", "outer", "types"))
            and isinstance(output.get("present"), list)
            and all(isinstance(f, dict) and isinstance(f.get("changes"), dict)
                    and all(isinstance(c, dict) and isinstance(c.get("guard"), (str, type(None)))
                            for c in f["changes"].values())
                    for f in output["functions"].values())):
        raise AnalyzerError("context: 出力の形式が違います")
    return output


def _apply_guards(report: dict, plan: Plan, after: dict) -> None:
    functions = {f["id"]: f for f in report["functions"]}
    for unit in plan.units:
        if unit["after"] or not unit["before"]:
            continue
        function = functions[unit["function"]]
        found = after.get("functions", {}).get(function["id"], {}).get("changes", {}).get(unit["id"])
        condition = found and found.get("guard")
        if not condition:
            continue
        for path in unit["before"]:
            top = node_at(function["flow"], path)
            for n in flat([top]):
                if n["op"] == "removed":
                    n["guard"] = condition
            for change in function["changes"]:
                old = change.get("before")
                if (change["kind"] == f"{top['kind']}_removed" and old
                        and (old["line"], old["text"]) == (top["before"]["line"], top["before"]["text"])):
                    change["guard"] = condition


def add_context(report: dict, hidden: dict, call: Callable[[str, dict], object]) -> None:
    """report["context"] を作る。作れなければ null にして、理由を警告に1件残す（比較は欠けない）。

    hidden は関数の id から、変更後の版で無効な行の範囲。call は (版, 要求) からアダプタの出力。
    """
    report["context"] = None

    def failed(reason: str) -> None:
        report["warnings"].append({"kind": "context_failed", "path": None,
                                   "message": "変更の流れの図の材料を作れませんでした", "detail": reason[:500]})

    try:
        plan = Plan(report["functions"], hidden)
        if not plan.units:
            return
        if not all("context" in a["capabilities"] for a in report["adapters"]):
            failed("言語アダプタが context に対応していません")
            return
        # 型の項目を新旧で比べるため、変更後で出てきた型を、変更前にも聞く
        outputs = {}
        for side in ("after", "before"):
            request = plan.requests[side]
            if side == "before":
                request["types"] = sorted(outputs["after"].get("types", {}))
            outputs[side] = _check(call(side, request)) if request["functions"] else {}
        _apply_guards(report, plan, outputs["after"])
    except Exception as error:  # 図の材料の失敗で、比較の結果を失わない
        failed(str(error) if isinstance(error, AnalyzerError) else f"{type(error).__name__}: {error}")
        return
    report["context"] = {"units": plan.units, "before": outputs["before"], "after": outputs["after"]}
