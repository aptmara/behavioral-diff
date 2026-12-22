"""関数の外の項目の新旧比較（言語に依存しない。kind は文字列として扱う）。"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field, replace
from difflib import SequenceMatcher

LABELS = {
    "import": "取り込み", "macro": "マクロ", "directive": "前処理の指示", "inactive": "無効な部分",
    "namespace": "名前空間", "type": "型", "forward": "型の前方宣言", "member": "メンバ変数", "constant": "列挙値", "variable": "変数",
    "alias": "型の別名", "using": "using", "declaration": "関数の宣言", "access": "アクセス指定", "check": "静的な検査",
    "macro_use": "マクロの呼び出し", "other": "分類できないもの",
}
KINDS = frozenset(LABELS)
MOVABLE = frozenset({"type", "variable", "constant", "alias", "macro", "declaration", "member"})
MAX_CHANGES = 500  # 1ファイルに載せる件数
MAX_TEXT = 300
BEFORE_CHANGE = 100  # 長い文を切るとき、違いの前に残す字数


@dataclass
class Change:
    """items は項目の一覧、index はその中の番号。"""

    op: str
    before: tuple | None  # (items, index)
    after: tuple | None
    counts: Counter = field(default_factory=Counter)  # まとめた子の件数（kind ごと）
    before_path: str | None = None
    after_path: str | None = None

    def item(self, after: bool):
        side = self.after if after else self.before
        return None if side is None else side[0][side[1]]

    @property
    def main(self):
        return self.item(True) or self.item(False)

    def identity(self) -> tuple:
        """構成が違っても同じ内容の変更は、1件にする。"""
        def one(item, path):
            return None if item is None else (path, item.kind, item.scope, item.name, item.line, item.text,
                                              item.access, item.shape)

        return self.op, one(self.item(False), self.before_path), one(self.item(True), self.after_path)


def unique(changes: list) -> list:
    """同じ変更をまとめる。まとめた子の件数は、構成ごとの大きい方。"""
    found: dict = {}
    for change in changes:
        known = found.setdefault(change.identity(), change)
        if known is not change:
            found[change.identity()] = replace(known, counts=known.counts | change.counts)
    return list(found.values())


def _groups(items: list, indexes: list, key) -> dict:
    result: dict = {}
    for i in indexes:
        result.setdefault(key(items[i]), []).append(i)
    return result


def _match(old: list, new: list) -> tuple[dict, set]:
    """(旧の番号 -> 新の番号, 中身が違う組の旧の番号)。"""
    pairs: dict = {}
    changed: set = set()

    def key(item):
        return item.kind, item.scope, item.name

    olds, news = _groups(old, range(len(old)), key), _groups(new, range(len(new)), key)
    for group, a in olds.items():
        b = news.get(group, [])
        if not b:
            continue
        matcher = SequenceMatcher(None, [old[i].shape for i in a], [new[j].shape for j in b], autojunk=False)
        replaced, rest_old, rest_new = [], [], []
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                pairs.update(zip(a[i1:i2], b[j1:j2]))
            else:
                replaced.append((a[i1:i2], b[j1:j2]))
        # 同じ中身が別の位置にあるものは、同じ項目（順序の変化は後で調べる）
        waiting: dict = {}
        for _, news_ in replaced:
            for j in news_:
                waiting.setdefault(new[j].shape, []).append(j)
        used: set = set()
        for olds_, _ in replaced:
            for i in olds_:
                if waiting.get(old[i].shape):
                    pairs[i] = waiting[old[i].shape].pop(0)
                    used.add(pairs[i])
        if group[0] == "declaration":  # 次に、同じ関数の宣言どうし
            functions: dict = {}
            for _, news_ in replaced:
                for j in news_:
                    if j not in used and new[j].function:
                        functions.setdefault(new[j].function, []).append(j)
            for olds_, _ in replaced:
                for i in olds_:
                    if i not in pairs and functions.get(old[i].function):
                        pairs[i] = functions[old[i].function].pop(0)
                        changed.add(i)
                        used.add(pairs[i])
        for olds_, news_ in replaced:
            rest_old = [i for i in olds_ if i not in pairs]
            rest_new = [j for j in news_ if j not in used]
            for i, j in zip(rest_old, rest_new):
                pairs[i] = j
                changed.add(i)
                used.add(j)

    # kind が変わっても、同じ名前が1つずつなら同じもの
    def named(item):
        return item.scope, item.name

    taken = set(pairs.values())
    olds = _groups(old, [i for i in range(len(old)) if i not in pairs and old[i].name], named)
    news = _groups(new, [j for j in range(len(new)) if j not in taken and new[j].name], named)
    for group, a in olds.items():
        b = news.get(group, [])
        if len(a) == 1 and len(b) == 1:
            pairs[a[0]] = b[0]
            changed.add(a[0])
    changed.update(i for i, j in pairs.items() if old[i].access != new[j].access)
    return pairs, changed


def _longest_increasing(values: list) -> set:
    """最長の増加部分列に入る位置。"""
    tails, ends, previous = [], [], []
    for n, value in enumerate(values):
        at, high = 0, len(tails)
        while at < high:
            middle = (at + high) // 2
            at, high = (middle + 1, high) if tails[middle] < value else (at, middle)
        previous.append(ends[at - 1] if at else None)
        if at == len(tails):
            tails.append(value)
            ends.append(n)
        else:
            tails[at], ends[at] = value, n
    found, n = set(), ends[-1] if ends else None
    while n is not None:
        found.add(n)
        n = previous[n]
    return found


def _reordered(old: list, new: list, pairs: dict) -> list:
    """同じ親の下で順序が変わった組と、別の親の下へ移った組の旧の番号。"""
    siblings: dict = {}
    moved = []
    for i in sorted(pairs):
        j = pairs[i]
        a, b = old[i].parent, new[j].parent
        if (a is None and b is None) or (a is not None and b is not None and pairs.get(a) == b):
            siblings.setdefault(b, []).append(i)
        else:
            moved.append(i)
    for group in siblings.values():
        kept = _longest_increasing([pairs[i] for i in group])
        moved += [i for n, i in enumerate(group) if n not in kept]
    return sorted(moved)


def _folded(items: list, indexes: list) -> dict:
    """追加・削除された型の中身は、型の1件にまとめる。まとめ先の番号 -> 子の kind ごとの件数。"""
    chosen = set(indexes)
    result: dict = {}
    root: dict = {}
    for i in indexes:  # 親は子より前にある
        parent, top = items[i].parent, None
        while parent is not None:
            if parent in root:
                top = root[parent]
                break
            if parent in chosen and items[parent].kind == "type":
                top = parent
            parent = items[parent].parent
        if top is None:
            result.setdefault(i, Counter())
        else:
            root[i] = top
            result.setdefault(top, Counter())[items[i].kind] += 1
    return result


def compare(old: list, new: list) -> list[Change]:
    pairs, changed = _match(old, new)
    result = [Change("changed", (old, i), (new, pairs[i])) for i in sorted(changed)]
    result += [Change("reordered", (old, i), (new, pairs[i])) for i in _reordered(old, new, pairs)]
    removed = [i for i in range(len(old)) if i not in pairs]
    taken = set(pairs.values())
    added = [j for j in range(len(new)) if j not in taken]
    result += [Change("removed", (old, i), None, counts) for i, counts in _folded(old, removed).items()]
    result += [Change("added", None, (new, j), counts) for j, counts in _folded(new, added).items()]
    return result


def _subtree(items: list, root: int) -> tuple[list, list]:
    """(root とその子孫。scope は root の中での相対, 元の番号)。"""
    numbers = {root: 0}
    for i in range(root + 1, len(items)):
        if items[i].parent in numbers:
            numbers[i] = len(numbers)
    top = items[root]
    inside = f"{top.scope}::{top.name}" if top.scope else top.name
    result = [replace(top, scope="", parent=None, access=None)]
    for i in list(numbers)[1:]:
        scope = items[i].scope
        if scope == inside or scope.startswith(inside + "::"):
            scope = scope[len(inside) + 2:]
        result.append(replace(items[i], scope=scope, parent=numbers[items[i].parent]))
    return result, list(numbers)


def _deep(items: list) -> list:
    return [(i.kind, i.scope, i.name, i.shape, i.access, i.parent) for i in items]


def _inner_changes(move: Change) -> list[Change]:
    """移動した項目の中の違い。"""
    old_items, old_root = move.before
    new_items, new_root = move.after
    old, old_numbers = _subtree(old_items, old_root)
    new, new_numbers = _subtree(new_items, new_root)
    if _deep(old) == _deep(new):
        return []
    result = []
    for change in compare(old, new):
        result.append(replace(
            change,
            before=None if change.before is None else (old_items, old_numbers[change.before[1]]),
            after=None if change.after is None else (new_items, new_numbers[change.after[1]]),
            before_path=move.before_path, after_path=move.after_path))
    return result


def _children(side: tuple) -> set:
    items, root = side
    # アクセス指定や前処理の行は、どの型にもあるので数えない
    return {(item.kind, item.name) for item in items
            if item.parent == root and item.name and item.kind not in ("access", "directive")}


def _similar(removed: Change, added: Change) -> bool:
    """scope の違う型を同じものとみなせるか。直接の子の共通が、両側の半分以上。"""
    old, new = _children(removed.before), _children(added.after)
    common = len(old & new)
    return bool(common) and common * 2 >= len(old) and common * 2 >= len(new)


def relocate(by_file: dict) -> set:
    """削除と追加の組を moved にする。by_file は path -> [Change]。戻り値は移動元の path。

    別のファイルへは、kind・scope・name（宣言は関数も）が同じもの。型だけは、子が似ていれば scope が違っても
    （同じファイルの中でも）よい。どれも、両側に1つずつのときだけ。
    """
    sources: set = set()

    def pass_(key, accept) -> None:
        added: dict = {}
        removed: dict = {}
        for path, changes in by_file.items():
            for change in changes:
                item = change.main
                if change.op in ("added", "removed") and item.kind in MOVABLE and item.name:
                    table = added if change.op == "added" else removed
                    table.setdefault(key(item), []).append((path, change))
        for found, new in added.items():
            old = removed.get(found, [])
            if len(new) != 1 or len(old) != 1:
                continue
            (new_path, gain), (old_path, loss) = new[0], old[0]
            if not accept(old_path, loss, new_path, gain):
                continue
            move = Change("moved", loss.before, gain.after,
                          before_path=loss.before_path, after_path=gain.after_path)
            by_file[old_path].remove(loss)
            by_file[new_path].remove(gain)
            by_file[new_path] += [move, *_inner_changes(move)]
            if old_path != new_path:
                sources.add(old_path)

    pass_(lambda item: (item.kind, item.scope, item.name, item.function if item.kind == "declaration" else None),
          lambda old_path, loss, new_path, gain: old_path != new_path)
    pass_(lambda item: (item.kind, item.name if item.kind == "type" else (item.scope, item.name)),
          lambda old_path, loss, new_path, gain: gain.main.kind == "type" and gain.main.scope != loss.main.scope
          and _similar(loss, gain))
    return sources


def _clip(before: str | None, after: str | None) -> tuple:
    """長い文は、最初に違う所が見えるように切る。"""
    texts = [before, after]
    if all(t is None or len(t) <= MAX_TEXT for t in texts):
        return before, after
    start = 0
    if before is not None and after is not None and before != after:
        same = next((n for n, (a, b) in enumerate(zip(before, after)) if a != b), min(len(before), len(after)))
        start = max(0, same - BEFORE_CHANGE)

    def one(text):
        if text is None:
            return None
        if start:
            text = "…" + text[start:]
        return text if len(text) <= MAX_TEXT else text[:MAX_TEXT - 1] + "…"

    return one(before), one(after)


def _scope_doc(side) -> str | None:
    """囲んでいる型の説明。"""
    if side is None:
        return None
    items, index = side
    parent = items[index].parent
    while parent is not None and items[parent].kind != "type":
        parent = items[parent].parent
    return None if parent is None else items[parent].doc


def render(changes: list, labels: dict, function_ids: dict) -> tuple[list, int]:
    """(report.json の outside_changes, 省いた件数)。function_ids は (op, 関数の key) -> id。"""
    def label(kind: str) -> str:
        return labels.get(f"outside_{kind}") or LABELS[kind]

    def line(change: Change) -> tuple:
        item = change.main
        return item.line, item.end_line

    changes = sorted(unique(changes), key=line)
    result = []
    for change in changes[:MAX_CHANGES]:
        old, new, main = change.item(False), change.item(True), change.main
        texts = _clip(old.text if old else None, new.text if new else None)
        sides = [None if item is None else {
            "path": path, "line": item.line, "end_line": item.end_line, "text": text, "access": item.access,
            "label": label(item.kind), "scope": item.scope} for item, path, text in
            ((old, change.before_path, texts[0]), (new, change.after_path, texts[1]))]
        text_same = change.op == "changed" and all(sides[0][k] == sides[1][k] for k in ("text", "access", "label"))
        function_id = None
        if main.kind == "declaration" and change.op in ("added", "removed"):
            function_id = function_ids.get((change.op, main.function))
        result.append({
            "op": change.op, "kind": main.kind, "label": label(main.kind), "scope": main.scope, "name": main.name,
            "scope_doc": _scope_doc(change.after) or _scope_doc(change.before),
            "doc": (new.doc if new else None) or (old.doc if old else None), "function_id": function_id,
            "children": [{"kind": kind, "label": label(kind), "count": count}
                         for kind, count in sorted(change.counts.items())],
            "text_same": text_same, "before": sides[0], "after": sides[1]})
    return result, max(0, len(changes) - MAX_CHANGES)
