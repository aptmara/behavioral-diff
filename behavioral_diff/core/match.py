"""関数の集約と新旧の対応付け（技術設計書 §3）。"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from .facts import Function, Node
from .treediff import root_hashes

MIN_SIMILARITY = 0.5
MIN_MARGIN = 0.1


@dataclass(eq=False)
class Record:
    """同じ内容の関数を、使った単位をまとめて 1 件にしたもの。"""

    function: Function
    units: set = field(default_factory=set)  # 単位の key
    contexts: dict = field(default_factory=dict)  # 版をまたいで同じ単位を指す名前 -> 構成の identity
    instances: set = field(default_factory=set)  # (単位の key, context, identity)
    configs: list = field(default_factory=list)  # [(identity, fields)]
    inactive: dict = field(default_factory=dict)  # context -> (関数の開始行, [Inactive])
    accesses: set = field(default_factory=set)  # (name, mode)
    unresolved: dict = field(default_factory=dict)  # (text, reason) -> line


@dataclass
class Pair:
    match: str
    before: Record | None
    after: Record | None
    before_identities: set | None = None  # 組の根拠になった構成。None なら絞らない
    after_identities: set | None = None


def aggregate(instances) -> list[Record]:
    """instances は (Function, 単位の key, context, identity, fields) の列。"""
    records: dict[tuple, Record] = {}
    for function, unit_key, context, identity, config_fields in instances:
        content = (function.key, function.path, *_content(function))
        record = records.get(content)
        if record is None:
            record = records[content] = Record(function)
        record.units.add(unit_key)
        record.contexts[context] = identity
        record.instances.add((unit_key, context, identity))
        record.inactive[context] = (function.start, function.inactive)
        if all(identity != existing for existing, _ in record.configs):
            record.configs.append((identity, config_fields))
        record.accesses.update((a.name, a.mode) for a in function.accesses)
        for item in function.unresolved:
            record.unresolved.setdefault((item.text, item.reason), item.line)
    return list(records.values())


def _shapes(roots: list[Node]) -> Counter:
    result: Counter = Counter()
    stack = list(roots)
    while stack:
        node = stack.pop()
        result[(node.kind, node.shape)] += 1
        stack.extend(node.children)
    return result


def body_similarity(a: Function, b: Function) -> float:
    left, right = _shapes(a.roots), _shapes(b.roots)
    total = sum(left.values()) + sum(right.values())
    return 2 * sum((left & right).values()) / total if total else 0.0


def _content(function: Function) -> tuple:
    return function.signature_shape, root_hashes(function.roots), function.tokens


def _link_instances(before: list[Record], after: list[Record]) -> list[tuple]:
    """同じ単位の中で、関数の出現どうしを組にする。戻り値は (旧, 旧の identity, 新, 新の identity)。

    構成の identity が同じもの、関数の内容が同じもの、の順に優先し、残りは順番で組にする。
    """
    def instances(records):
        return sorted(((unit, context, identity, record) for record in records
                       for unit, context, identity in record.instances), key=lambda i: (i[0], i[1]))

    old, new = instances(before), instances(after)
    links = []
    for same_identity, same_content in ((True, True), (True, False), (False, True), (False, False)):
        for item in list(old):
            unit, _, identity, record = item
            for other in new:
                if (other[0] == unit and (not same_identity or other[2] == identity)
                        and (not same_content or _content(other[3].function) == _content(record.function))):
                    links.append((record, identity, other[3], other[2]))
                    old.remove(item)
                    new.remove(other)
                    break
    return links


def _match_key(before: list[Record], after: list[Record]) -> tuple[list[Pair], list[Record], list[Record]]:
    """同じ key の中の対応。同じ単位から来たものどうしを組にし、残りは似た順に 1 対 1。"""
    def pair(a: Record, b: Record, identities=None) -> Pair:
        same = a.function.signature_shape == b.function.signature_shape
        return Pair("same_signature" if same else "signature_changed", a, b, *(identities or (None, None)))

    linked: dict[tuple, tuple[set, set]] = {}
    for a, old_identity, b, new_identity in _link_instances(before, after):
        identities = linked.setdefault((a, b), (set(), set()))
        identities[0].add(old_identity)
        identities[1].add(new_identity)
    pairs = [pair(a, b, linked[a, b]) for a in before for b in after if (a, b) in linked]
    old = [a for a in before if all(p.before is not a for p in pairs)]
    new = [b for b in after if all(p.after is not b for p in pairs)]
    ranked = sorted(((a, b) for a in old for b in new), key=lambda ab: (
        ab[0].function.path == ab[1].function.path,
        bool({i for i, _ in ab[0].configs} & {i for i, _ in ab[1].configs}),
        _content(ab[0].function) == _content(ab[1].function),
        body_similarity(ab[0].function, ab[1].function)), reverse=True)
    for a, b in ranked:
        if a in old and b in new:
            pairs.append(pair(a, b))
            old.remove(a)
            new.remove(b)
    return pairs, old, new


def _unique_best(old: list[Record], new: list[Record]):
    """0.5 以上で、行と列の 2 位との差がどちらも 0.1 以上の組。"""
    scores = {(i, j): body_similarity(a.function, b.function)
              for i, a in enumerate(old) for j, b in enumerate(new)}
    for (i, j), score in sorted(scores.items(), key=lambda item: -item[1]):
        if score < MIN_SIMILARITY:
            return None
        rivals = [s for (x, y), s in scores.items() if (x == i) != (y == j)]
        if all(score - s >= MIN_MARGIN - 1e-9 for s in rivals):
            return old[i], new[j]
    return None


def match(before: list[Record], after: list[Record], failed_before=None, failed_after=None) -> list[Pair]:
    """failed_* は単位の key を受け取り、その版で解析できなかったかを返す。

    相手の版で失敗した単位だけから来た関数は、追加・削除にせず捨てる。
    """
    failed_before = failed_before or (lambda key: False)
    failed_after = failed_after or (lambda key: False)
    by_key: dict[str, tuple[list, list]] = {}
    for record in before:
        by_key.setdefault(record.function.key, ([], []))[0].append(record)
    for record in after:
        by_key.setdefault(record.function.key, ([], []))[1].append(record)

    pairs: list[Pair] = []
    by_name: dict[tuple, tuple[list, list]] = {}
    for old, new in by_key.values():
        matched, old, new = _match_key(old, new)
        pairs.extend(matched)
        for record in old:
            if not all(failed_after(u) for u in record.units):
                by_name.setdefault((record.function.scope, record.function.name), ([], []))[0].append(record)
        for record in new:
            if not all(failed_before(u) for u in record.units):
                by_name.setdefault((record.function.scope, record.function.name), ([], []))[1].append(record)

    for old, new in by_name.values():
        if len(old) == 1 and len(new) == 1:
            pairs.append(Pair("signature_changed", old[0], new[0]))
            continue
        while old and new:
            best = _unique_best(old, new)
            if best is None:
                break
            pairs.append(Pair("signature_changed", *best))
            old.remove(best[0])
            new.remove(best[1])
        ambiguous = bool(old and new)
        pairs.extend(Pair("ambiguous" if ambiguous else "removed", r, None) for r in old)
        pairs.extend(Pair("ambiguous" if ambiguous else "added", None, r) for r in new)
    return pairs
