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


def contexts(before: Plan | None, after: Plan | None, renames: dict | None = None) -> tuple[dict, dict, set]:
    """版をまたいで同じ単位を指す名前。戻り値は (旧の 単位 id -> 名前, 新の 単位 id -> 名前, 対応を決められない名前)。

    同じ key の単位が複数なら、構成の identity が同じもの、fields の一致する項目が多いもの、の順に組にする。
    renames は改名した単位の 旧 key -> 新 key で、旧の単位は新 key として扱う。
    """
    groups: list[dict] = [{}, {}]
    for side, plan, renamed in zip(groups, (before, after), (renames or {}, {})):
        for unit in plan.units.values() if plan else ():
            side.setdefault(renamed.get(unit.key, unit.key), []).append(unit)
    names: list[dict] = [{}, {}]
    undecided: set = set()
    for key in sorted(groups[0].keys() | groups[1].keys()):
        old, new = groups[0].get(key, []), groups[1].get(key, [])
        if len(old) <= 1 and len(new) <= 1:
            for side, units in zip(names, (old, new)):
                side.update((unit.id, key) for unit in units)
            continue
        pairs, ambiguous = _pair(before, old, after, new)
        for number, (a, b) in enumerate(pairs):
            names[0][a.id] = names[1][b.id] = f"{key}#{number}"
        for side, label, units in ((names[0], "before", old), (names[1], "after", new)):
            for number, unit in enumerate(u for u in units if u.id not in side):
                side[unit.id] = f"{key}#{label}{number}"
        if ambiguous:  # 1つの同点は残りの組にも響くので、その key の単位をまとめて示す
            undecided.update(side[u.id] for side, units in ((names[0], old), (names[1], new)) for u in units)
    return names[0], names[1], undecided


def _pair(before: Plan, old: list, after: Plan, new: list) -> tuple[list, bool]:
    """(同じ key の単位の組, 同点で決めた組があるか)。"""
    pairs, rest_old, rest_new = [], [], list(new)
    for a in old:
        identity = before.configs[a.config].identity
        b = next((u for u in rest_new if after.configs[u.config].identity == identity), None)
        if b is None:
            rest_old.append(a)
        else:
            pairs.append((a, b))
            rest_new.remove(b)

    def score(i: int, j: int) -> int:
        x, y = before.configs[rest_old[i].config].fields, after.configs[rest_new[j].config].fields
        return sum(1 for name in x.keys() & y.keys() if x[name] == y[name])

    scores = {(i, j): score(i, j) for i in range(len(rest_old)) for j in range(len(rest_new))}
    ambiguous = False
    free = dict(scores)
    for (i, j), value in sorted(scores.items(), key=lambda item: (-item[1], item[0])):
        if (i, j) not in free:
            continue
        if any(v == value and (x == i) != (y == j) for (x, y), v in free.items()):
            ambiguous = True
        pairs.append((rest_old[i], rest_new[j]))
        free = {(x, y): v for (x, y), v in free.items() if x != i and y != j}
    return pairs, ambiguous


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
