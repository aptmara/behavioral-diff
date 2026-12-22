"""解析結果を突き合わせて report.json の辞書を作る。"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import treediff
from .changes import build_changes
from .facts import Extract, Plan, is_safe_path
from .match import Pair, aggregate, match
from .ports import ChangedFile
from .select import Selection, contexts, supported
from .structure import build_structure

PATH_KINDS = frozenset({"condition", "loop", "switch", "case", "exit", "try"})


@dataclass
class AdapterRun:
    """1 つのアダプタの両版の結果。失敗した版は error に理由を入れる。"""

    extensions: frozenset
    selection: Selection
    plan_before: Plan | None = None
    plan_after: Plan | None = None
    extract_before: Extract | None = None
    extract_after: Extract | None = None
    error_before: str | None = None
    error_after: str | None = None

    def side(self, after: bool) -> tuple:
        if after:
            return self.plan_after, self.extract_after, self.error_after, self.selection.after_units
        return self.plan_before, self.extract_before, self.error_before, self.selection.before_units


@dataclass
class _Side:
    plan: Plan | None
    extract: Extract | None
    error: str | None
    selected: list
    failed: dict = field(default_factory=dict)  # 単位の key -> 診断
    ok: set = field(default_factory=set)  # 単位の key

    def is_failed(self, key: str) -> bool:
        return self.error is not None or key in self.failed


def _side(run: AdapterRun, after: bool) -> _Side:
    side = _Side(*run.side(after))
    if side.plan is None:
        side.error = side.error or "解析の準備に失敗しました"
        return side
    for unit_id in side.selected:
        key = side.plan.units[unit_id].key
        result = side.extract.units.get(unit_id) if side.extract else None
        if result is None:
            side.failed.setdefault(key, []).append(side.error or "結果がありません")
        elif result.status != "ok":
            first = result.diagnostics[0] if result.diagnostics else None
            detail = f"{first.path}:{first.line}: {first.message}" if first else "診断がありません"
            side.failed.setdefault(key, []).append(detail)
        else:
            side.ok.add(key)
    side.ok -= side.failed.keys()
    return side


def _split_scope(scope: str) -> list[str]:
    parts, depth, current, i = [], 0, "", 0
    while i < len(scope):
        if depth == 0 and (scope.startswith("::", i) or scope[i] == "."):
            parts.append(current)
            current = ""
            i += 2 if scope[i] == ":" else 1
            continue
        depth += {"<": 1, "(": 1, ">": -1, ")": -1}.get(scope[i], 0)
        current += scope[i]
        i += 1
    parts.append(current)
    return [p for p in parts if p]


def short_name(scope: str, name: str) -> str:
    parts = _split_scope(scope)
    return f"{parts[-1]}::{name}" if parts else name


def _instances(side: _Side):
    if side.extract is None:
        return []
    names = contexts(side.plan)
    result = []
    for function in side.extract.functions:
        unit = side.plan.units[function.unit]
        if unit.key not in side.ok:
            continue
        config = side.plan.configs[unit.config]
        result.append((function, unit.key, names[unit.id], config.identity, config.fields))
    return result


def _outside(before: _Side, after: _Side, old_path: str | None, new_path: str | None) -> str | None:
    """関数外の比較結果。"changed"（変更あり）、"unknown"（比較できない）、None。"""
    def shapes(side: _Side, path: str | None) -> dict:
        if side.extract is None or path is None:
            return {}
        names = contexts(side.plan)
        return {names[f.unit]: f.outside_shape for f in side.extract.files
                if f.path == path and side.plan.units[f.unit].key in side.ok}

    old, new = shapes(before, old_path), shapes(after, new_path)
    if old_path is None or new_path is None:  # ファイルの追加・削除は、ある側に関数外があれば変更
        return "changed" if old or new else None
    if not old or not new:
        return "unknown" if old or new else None
    common = old.keys() & new.keys()
    changed = any(old[c] != new[c] for c in common) if common else set(old.values()) != set(new.values())
    return "changed" if changed else None


def _renames(before: _Side, after: _Side, changed_files: list[ChangedFile]) -> dict[str, str]:
    """改名で key が変わった解析単位。旧 key -> 新 key。"""
    if before.plan is None or after.plan is None:
        return {}
    old = {u.key for u in before.plan.units.values()}
    new = {u.key for u in after.plan.units.values()}
    return {f.old_path: f.new_path for f in changed_files
            if f.old_path and f.new_path and f.old_path != f.new_path
            and f.old_path in old - new and f.new_path in new - old}


def _one_sided(before: _Side, after: _Side, renames: dict, changed_files: list[ChangedFile]) -> tuple[set, set]:
    """ファイルは両版にあるのに、片方の版の plan にしかない単位の key。戻り値は (旧だけ, 新だけ)。"""
    if before.plan is None or after.plan is None:
        return set(), set()
    old = {u.key for u in before.plan.units.values()}
    new = {u.key for u in after.plan.units.values()}
    added = {f.new_path for f in changed_files if f.old_path is None}
    deleted = {f.old_path for f in changed_files if f.new_path is None}
    return ({k for k in old - deleted if renames.get(k, k) not in new},
            new - added - old - set(renames.values()))


def _unexplained_inputs(before: _Side, after: _Side, changed_files: list[ChangedFile]) -> tuple[set, set]:
    """選んだ単位の入力のうち、版で違うもの。戻り値は (内容が違う, 片方の版にしかない)。"""
    if before.plan is None or after.plan is None:
        return set(), set()
    old = {p: h for u in before.plan.units.values() for p, h in u.inputs.items()}
    new = {p: h for u in after.plan.units.values() for p, h in u.inputs.items()}
    paths = {p for side in (before, after) for unit_id in side.selected for p in side.plan.units[unit_id].inputs}
    renamed = set()
    for f in changed_files:  # 内容が同じ改名は、変更ではない
        if f.old_path != f.new_path and f.old_path in old and old[f.old_path] == new.get(f.new_path):
            renamed |= {f.old_path, f.new_path}
    different = {p for p in paths - renamed if old.get(p) != new.get(p)}
    both = {p for p in different if p in old and p in new}
    return both, different - both


def _analyzed(before: _Side, after: _Side, item: ChangedFile) -> bool:
    if before.error or after.error:  # 片方の版がなければ、追加・削除のファイルでも比較はできていない
        return False

    def covered(side: _Side, path: str) -> bool:
        if side.plan is None:
            return False
        if any(path in u.inputs and u.key in side.ok and u.id in side.selected for u in side.plan.units.values()):
            return True
        return bool(side.extract) and any(f.path == path for f in side.extract.files)

    return all(covered(side, path) for side, path in ((before, item.old_path), (after, item.new_path)) if path)


def _location(record) -> dict | None:
    if record is None:
        return None
    f = record.function
    return {"path": f.path, "start": f.start, "end": f.end}


def build_report(runs: list[AdapterRun], changed_files: list[ChangedFile], comparison: dict,
                 title: str, source_extensions=frozenset()) -> dict:
    """source_extensions は既知のソース拡張子。どのアダプタも対応しないものを未対応言語に数える。"""
    added_lines = {f.new_path: f.added_lines for f in changed_files if f.new_path}
    removed_lines = {f.old_path: f.removed_lines for f in changed_files if f.old_path}
    extensions = frozenset().union(*(run.extensions for run in runs)) if runs else frozenset()

    warnings: list[dict] = []
    adapters: list[dict] = []
    functions: list[dict] = []
    config_table: dict[str, dict] = {}
    config_changes: list[dict] = []
    unchanged: dict[tuple, dict] = {}
    outside: set[str] = set()
    changed_keys: set[tuple] = set()
    unclassified: dict[tuple, dict] = {}
    outside_unknown: set[str] = set()
    explained: set[str] = set()  # 解析の失敗などを別の警告で示したパス
    failed_inputs: set[str] = set()
    compared_inputs: set[str] = set()  # 解析できた単位が持つ入力
    inputs_different: set[str] = set()
    inputs_one_sided: set[str] = set()
    one_sided_keys: set[str] = set()
    units_total = units_ok = 0
    analyzed: dict[str, bool] = {}

    def warn(kind: str, path: str | None, message: str, detail: str = "") -> None:
        warnings.append({"kind": kind, "path": path, "message": message, "detail": detail})

    for run in runs:
        before, after = _side(run, False), _side(run, True)
        info = (after.plan or before.plan)
        name = info.info.name if info else ""
        capabilities: list[str] = []
        if info:
            info = info.info
            capabilities = list(info.capabilities)
            if before.plan and after.plan:
                capabilities = [c for c in capabilities if c in before.plan.info.capabilities]
            adapters.append({"name": info.name, "version": info.version, "language": info.language,
                             "facts_schema": info.facts_schema, "capabilities": capabilities,
                             "labels": info.labels})

        if before.error:
            warn("before_failed", None, "変更前を解析できないため、比較できませんでした"
                 f"（変更後の解析成功 {len(after.ok)} / {len(after.ok | after.failed.keys())} 単位）", before.error)
        if after.error:
            warn("unit_failed", None, "変更後を解析できませんでした", after.error)
        for side, label in ((before, "変更前"), (after, "変更後")):
            for note in side.plan.notes if side.plan else ():
                warn("not_analyzed", None, f"{label}に解析していないものがあり、変更の有無は分かりません", note)
        renames = _renames(before, after, changed_files)
        old_names = {new: old for old, new in renames.items()}

        def failed_before(key):  # key は新旧どちらの名前でもよい
            return before.is_failed(old_names.get(key, key))

        def failed_after(key):
            return after.is_failed(renames.get(key, key))

        # 改名した単位は、新旧で 1 件に数える
        keys = {renames.get(k, k) for k in before.ok | before.failed.keys()} | after.ok | after.failed.keys()
        for key in sorted(keys):
            old_key = old_names.get(key, key)
            failed_old, failed_new = before.failed.get(old_key), after.failed.get(key)
            if failed_new and not after.error:
                warn("unit_failed", key if is_safe_path(key) else None, "解析できませんでした", failed_new[0])
            elif failed_old and not failed_new and not before.error:
                warn("before_failed", old_key if is_safe_path(old_key) else None,
                     "変更前を解析できないため、比較できませんでした", failed_old[0])
        units_total += len(keys)
        units_ok += sum(1 for k in keys if not failed_before(k) and not failed_after(k))

        for side in (before, after):
            for unit_id in side.selected if side.plan else ():
                unit = side.plan.units[unit_id]
                if side.is_failed(unit.key):
                    explained.update(unit.inputs, [unit.key])
                # 片方の版でも失敗した単位は、入力を比較できていない
                lost = failed_before(unit.key) or failed_after(unit.key)
                (failed_inputs if lost else compared_inputs).update(unit.inputs)

        only_old, only_new = _one_sided(before, after, renames, changed_files)
        one_sided_keys |= only_old | only_new
        for side, only, label, counted in ((before, only_old, "変更前", "削除"), (after, only_new, "変更後", "追加")):
            listed = sorted(only - side.failed.keys()) if not side.error else []
            if listed:
                explained.update(listed)
                warn("unit_one_sided", listed[0] if len(listed) == 1 and is_safe_path(listed[0]) else None,
                     f"{label}の版にしか解析単位がないため、比較できませんでした（関数の{counted}には数えていません）",
                     f"{len(listed)}件: {', '.join(listed[:20])}")

        different, one_sided = _unexplained_inputs(before, after, changed_files)
        inputs_different |= different
        inputs_one_sided |= one_sided

        pairs = match(aggregate(_instances(before)), aggregate(_instances(after)), failed_before, failed_after)
        added_paths = {f.new_path for f in changed_files if f.old_path is None}
        deleted_paths = {f.old_path for f in changed_files if f.new_path is None}
        for pair in pairs:
            if pair.before is None and pair.after.units <= only_new and pair.after.function.path not in added_paths:
                continue
            if pair.after is None and pair.before.units <= only_old and pair.before.function.path not in deleted_paths:
                continue
            record = _function_record(pair, name, capabilities, added_lines, removed_lines, config_table)
            if record is None:
                old, function = pair.before.function, pair.after.function
                hidden = old.tokens is not None and function.tokens is not None and old.tokens != function.tokens
                (unclassified if hidden else unchanged).setdefault((name, function.path, function.key), {
                    "display": function.display, "short_name": short_name(function.scope, function.name),
                    "line": function.start})
            else:
                functions.append(record)
                if pair.after:
                    changed_keys.add((name, pair.after.function.path, pair.after.function.key))

        for item in changed_files:
            if not (supported(item.old_path, run.extensions) or supported(item.new_path, run.extensions)):
                continue
            analyzed[item.path] = _analyzed(before, after, item)
            result = _outside(before, after, item.old_path, item.new_path)
            if result == "changed":
                outside.add(item.path)
            elif result == "unknown" and not (before.error or after.error):
                outside_unknown.add(item.path)
        for path in run.selection.unresolved_files:
            warn("unresolved_file", path, "この変更ファイルを使う解析単位が見つからず、解析していません")
        for change in run.selection.config_changes:
            config_changes.append({"adapter": name, **change})
            warn("config_changed", None, "コンパイル条件などの構成が変わりました",
                 f"影響する解析単位: {len(change['units'])}件（{', '.join(change['units'][:5])}）")

    for path in sorted(outside):
        warn("outside_changed", path, "関数外、または今の構成で無効な部分に、中身を解析していない変更があります")
    for item in changed_files:
        if item.path in outside_unknown and not {item.old_path, item.new_path} & explained:
            warn("outside_unknown", item.path, "片方の版の情報がないため、関数外を比較できませんでした")
    for (_, path, _), value in sorted(unclassified.items()):
        warn("unclassified_changed", path, "関数内に分類できない変更があります", value["display"])
    unsupported = sorted(f.path for f in changed_files
                         if supported(f.path, source_extensions) and not supported(f.path, extensions))
    if unsupported:
        warn("unsupported_language", None, f"未対応言語のソースが {len(unsupported)} 件変更されています",
             ", ".join(unsupported[:20]))

    # Git の差分に出ない入力の変更（対象外の拡張子、作業ツリーの変更、生成ヘッダーなど）
    # 失敗の警告で示せるのは、その入力を持つ単位がすべて失敗した場合だけ
    known = set(unsupported) | (failed_inputs - compared_inputs) | one_sided_keys | {w["path"] for w in warnings}
    for item in changed_files:
        if supported(item.old_path, extensions) or supported(item.new_path, extensions):
            known.update((item.old_path, item.new_path))
    for paths, message in ((inputs_different - known, "新旧で内容が違う入力がありますが、差分に含まれていません"),
                           (inputs_one_sided - known, "片方の版にしかない入力があり、変更を確認できていません")):
        if paths:
            listed = sorted(paths)
            warn("input_unchecked", listed[0] if len(listed) == 1 else None, message,
                 f"{len(listed)}件: {', '.join(listed[:20])}")

    def order(f: dict):
        where = f["after"] or f["before"]
        is_path = any(c["kind"].rsplit("_", 1)[0] in PATH_KINDS for c in f["changes"])
        return (0 if is_path else 1, where["path"], where["start"], f["display"])

    functions.sort(key=order)
    change_number = 0
    for number, function in enumerate(functions, 1):
        function["id"] = f"F{number:03d}"
        for change in function["changes"]:
            change_number += 1
            change["id"] = f"D{change_number:03d}"

    files = []
    for item in changed_files:
        if not (supported(item.old_path, extensions) or supported(item.new_path, extensions)):
            continue
        paths = {item.old_path, item.new_path}

        files.append({
            "path": item.path, "status": item.status, "analyzed": analyzed.get(item.path, False),
            "lines": {"added": len(item.added_lines), "removed": len(item.removed_lines)},
            "functions": [f["id"] for f in functions
                          if (f["after"] and f["after"]["path"] == item.new_path)
                          or (f["before"] and f["before"]["path"] == item.old_path)],
            "unchanged_functions": sorted(
                (value for key, value in unchanged.items()
                 if key[1] in paths and key not in changed_keys and key not in unclassified),
                key=lambda v: v["line"]),
            "unclassified_functions": sorted(
                (value for key, value in unclassified.items() if key[1] in paths), key=lambda v: v["line"]),
            "outside_changed": item.path in outside,
        })

    counts = {"added": 0, "removed": 0, "changed": 0}
    for function in functions:
        counts[function["match"] if function["match"] in ("added", "removed") else "changed"] += 1

    return {
        "schema": 1,
        "title": title,
        "comparison": comparison,
        "adapters": adapters,
        "summary": {
            "changed": counts["changed"], "added": counts["added"], "removed": counts["removed"],
            "unchanged": len(unchanged.keys() - changed_keys - unclassified.keys()),
            "unclassified": len(unclassified),
            "units_total": units_total, "units_ok": units_ok, "units_failed": units_total - units_ok,
            "unsupported_files": len(unsupported), "outside_changed": len(outside),
        },
        "warnings": warnings,
        "files": files,
        "functions": functions,
        "configs": list(config_table.values()),
        "declarations": [],
        "config_changes": config_changes,
    }


def _function_record(pair: Pair, adapter: str, capabilities: list, added_lines: dict, removed_lines: dict,
                     config_table: dict) -> dict | None:
    """変更がなければ None。"""
    before, after = pair.before, pair.after
    old = before.function if before else None
    new = after.function if after else None
    flow = treediff.diff(old.roots if old else [], new.roots if new else [])
    if old and new and old.signature_shape == new.signature_shape and not treediff.has_change(flow):
        return None

    changes = []
    if "statements" in capabilities:
        changes = build_changes(flow, old.roots if old else [], new.roots if new else [],
                                old.path if old else None, new.path if new else None,
                                "typed_comparisons" in capabilities)
    if "paths" not in capabilities:
        flow = []

    configs = []
    # 同じ単位どうしで組になった場合は、その単位の構成だけを示す
    for side_after, record, used in ((False, before, pair.before_identities), (True, after, pair.after_identities)):
        for identity, fields in (record.configs if record else ()):
            if used is not None and identity not in used:
                continue
            entry = config_table.get((adapter, identity))
            if entry is None:
                entry = config_table[(adapter, identity)] = {
                    "id": f"C{len(config_table) + 1:03d}", "adapter": adapter, "before": None, "after": None}
            entry["after" if side_after else "before"] = fields
            if entry["id"] not in configs:
                configs.append(entry["id"])

    main = new or old
    return {
        "id": "", "adapter": adapter, "display": main.display, "short_name": short_name(main.scope, main.name),
        "before_display": old.display if old else None, "after_display": new.display if new else None,
        "match": pair.match, "status": "static_only", "reason": "execution_not_enabled",
        "before": _location(before), "after": _location(after),
        "configs": sorted(configs), "changes": changes, "flow": flow,
        "structure": build_structure(before, after, added_lines, removed_lines, "state_accesses" in capabilities),
        "observations": [],
    }
