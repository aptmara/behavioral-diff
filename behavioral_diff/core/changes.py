"""flow から changes を作る。"""

from __future__ import annotations

from .facts import Node

_CONTEXT_KINDS = frozenset({"condition", "loop", "switch", "case"})
_CANDIDATE_KINDS = frozenset({"condition", "loop", "exit", "assign", "declare"})


def _index(roots: list[Node]) -> dict[tuple, list[Node]]:
    """flow の位置 (kind, line, text) から元の節を引く表。"""
    table: dict[tuple, list[Node]] = {}
    stack = list(reversed(roots))
    while stack:
        node = stack.pop()
        table.setdefault((node.kind, node.line, node.text), []).append(node)
        stack.extend(reversed(node.children))
    return table


def candidate_values(nodes: list[Node]) -> dict[str, list[str]]:
    """比較 x op k の k-1, k, k+1 と、真偽値の両値。"""
    numbers: dict[str, set[int]] = {}
    booleans: list[str] = []
    for node in nodes:
        for item in node.comparisons:
            if not item.certain:
                continue
            k = int(item.constant)
            for value in (k - 1, k, k + 1):
                if item.min is not None and value < int(item.min):
                    continue
                if item.max is not None and value > int(item.max):
                    continue
                numbers.setdefault(item.operand, set()).add(value)
        booleans.extend(node.booleans)
    result = {name: [str(v) for v in sorted(values)] for name, values in numbers.items()}
    for name in booleans:
        result.setdefault(name, ["true", "false"])
    return result


def _descendants(entry: dict, op: str) -> int:
    """同じ op の子孫の文の数。移動してきた文は数えない。"""
    return sum(1 + _descendants(c, op) for c in entry.get("children", ()) if c["op"] == op)


def _moved(entry: dict) -> int:
    """囲まれた、または囲みが外れただけの既存の文の数（移動した節だけを数え、その子孫は含めない）。"""
    return sum(1 if c.get("moved") else _moved(c) for c in entry.get("children", ()))


def build_changes(flow: list, before_roots: list[Node], after_roots: list[Node],
                  before_path: str | None, after_path: str | None, candidates: bool) -> list[dict]:
    """出現順の changes。id は呼び出し側で付ける。"""
    old_nodes, new_nodes = _index(before_roots), _index(after_roots)
    result: list[dict] = []

    def find(table: dict, entry: dict, side: str) -> list[Node]:
        position = entry[side]
        return table.get((entry["kind"], position["line"], position["text"]), []) if position else []

    def walk(entries: list, context: list[str]) -> None:
        for entry in entries:
            op = entry["op"]
            if op == "fold":
                continue
            if op != "same":
                change = {
                    "kind": f"{entry['kind']}_{op}",
                    "before": {"path": before_path, **entry["before"]} if entry["before"] else None,
                    "after": {"path": after_path, **entry["after"]} if entry["after"] else None,
                    "context": list(context),
                    "candidates": {},
                }
                if op in ("added", "removed"):
                    change["descendants"] = _descendants(entry, op)
                    change["moved"] = _moved(entry)
                if candidates and op in ("added", "changed") and entry["kind"] in _CANDIDATE_KINDS:
                    nodes = find(new_nodes, entry, "after")[:1]
                    if op == "changed":
                        nodes = find(old_nodes, entry, "before")[:1] + nodes
                    change["candidates"] = candidate_values(nodes)
                result.append(change)
            if op in ("added", "removed"):
                continue  # 子は descendants に含める。移動してきた子は変更ではない
            text = (entry["after"] or entry["before"])["text"]
            for child in entry["children"]:
                inner = context
                # ラムダの中身は後で呼ばれるので、付いている文の条件は足さない
                if entry["kind"] in _CONTEXT_KINDS and child.get("slot") != "lambda":
                    negate = entry["kind"] == "condition" and child.get("slot") == "else"
                    inner = [*context, f"!({text})" if negate else text]
                walk([child], inner)

    walk(flow, [])
    return result
