"""両版の plan と変更ファイルから、解析する単位を選ぶ。"""

from __future__ import annotations

from dataclasses import dataclass, field

from .facts import Plan
from .ports import ChangedFile


@dataclass
class Selection:
    before_units: list[str] = field(default_factory=list)  # before の plan の単位 id
    after_units: list[str] = field(default_factory=list)
    unresolved_files: list[str] = field(default_factory=list)
    config_changes: list[dict] = field(default_factory=list)  # {"before","after","units"}


def supported(path: str | None, extensions) -> bool:
    if not path:
        return False
    name = path.rsplit("/", 1)[-1]
    dot = name.rfind(".")
    return dot >= 0 and name[dot:].lower() in extensions


def _by_key(plan: Plan) -> dict[str, list]:
    groups: dict[str, list] = {}
    for unit in plan.units.values():
        groups.setdefault(unit.key, []).append(unit)
    for units in groups.values():
        units.sort(key=lambda u: (plan.configs[u.config].identity, sorted(u.inputs.items())))
    return groups


def contexts(plan: Plan) -> dict[str, str]:
    """版をまたいで同じ単位を指す名前。単位 id -> key（同じ key が複数なら順番を付ける）。"""
    result = {}
    for key, units in _by_key(plan).items():
        for index, unit in enumerate(units):
            result[unit.id] = key if len(units) == 1 else f"{key}#{index}"
    return result


def _signature(plan: Plan, units: list) -> list:
    return [(plan.configs[u.config].identity, sorted(u.inputs.items())) for u in units]


def select(before: Plan | None, after: Plan | None, changed: list[ChangedFile], extensions) -> Selection:
    """変更前の plan がなければ、変更ファイルを入力に持つ変更後の単位だけを選ぶ。

    変更後の plan がなければ比較できないので、何も選ばない。
    """
    selection = Selection()
    new_changed = {f.new_path for f in changed if supported(f.new_path, extensions)}

    if after is None:
        pass
    elif before is None:
        selection.after_units = [u.id for u in after.units.values() if new_changed & u.inputs.keys()]
    else:
        old_groups, new_groups = _by_key(before), _by_key(after)
        changes: dict[tuple, dict] = {}
        for key in sorted(old_groups.keys() | new_groups.keys()):
            old, new = old_groups.get(key, []), new_groups.get(key, [])
            if _signature(before, old) == _signature(after, new):
                continue
            selection.before_units.extend(u.id for u in old)
            selection.after_units.extend(u.id for u in new)
            old_ids = sorted(before.configs[u.config].identity for u in old)
            new_ids = sorted(after.configs[u.config].identity for u in new)
            if old and new and old_ids != new_ids:
                entry = changes.setdefault((tuple(old_ids), tuple(new_ids)), {
                    "before": before.configs[old[0].config].fields,
                    "after": after.configs[new[0].config].fields,
                    "units": [],
                })
                entry["units"].append(key)
        selection.config_changes = list(changes.values())

    old_inputs = {p for u in before.units.values() for p in u.inputs} if before else None
    new_inputs = {p for u in after.units.values() for p in u.inputs} if after else None
    for item in changed:
        sides = []
        if old_inputs is not None and supported(item.old_path, extensions):
            sides.append(item.old_path in old_inputs)
        if new_inputs is not None and supported(item.new_path, extensions):
            sides.append(item.new_path in new_inputs)
        if sides and not any(sides):
            selection.unresolved_files.append(item.path)
    return selection
