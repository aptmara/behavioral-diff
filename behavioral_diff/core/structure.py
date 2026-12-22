"""関数のコード構造の変化（技術設計書 §4）。"""

from __future__ import annotations

from .match import Record


def _lines(record: Record | None, changed_lines: dict) -> int:
    if record is None:
        return 0
    function = record.function
    return sum(1 for line in changed_lines.get(function.path, ()) if function.start <= line <= function.end)


def _modes(record: Record | None) -> dict[str, set]:
    result: dict[str, set] = {}
    for name, mode in (record.accesses if record else ()):
        result.setdefault(name, set()).update(("read", "write") if mode == "readwrite" else (mode,))
    return result


def build_structure(before: Record | None, after: Record | None,
                    added_lines: dict, removed_lines: dict, state: bool) -> dict:
    """added_lines は変更後のパス -> 行番号、removed_lines は変更前のパス -> 行番号。"""
    old, new = _modes(before) if state else {}, _modes(after) if state else {}
    accesses = [{"name": name, "before": sorted(old.get(name, ())), "after": sorted(new.get(name, ()))}
                for name in old.keys() | new.keys()]
    accesses.sort(key=lambda a: (a["before"] == a["after"], a["name"]))

    unresolved: dict[tuple, dict] = {}
    if state:
        for side, record in (("before", before), ("after", after)):
            for (text, reason), line in (record.unresolved.items() if record else ()):
                entry = unresolved.setdefault((text, reason), {"text": text, "line": line, "reason": reason, "side": []})
                entry["line"] = line
                entry["side"].append(side)

    return {
        "lines": {"added": _lines(after, added_lines), "removed": _lines(before, removed_lines)},
        "branches": {"before": before.function.branches if before else None,
                     "after": after.function.branches if after else None},
        "state_accesses": accesses,
        "unresolved_accesses": sorted(unresolved.values(), key=lambda u: (u["line"], u["text"])),
    }
