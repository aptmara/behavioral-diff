"""新旧の文の木を重ねて contracts.md の flow を作る。"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from difflib import SequenceMatcher

from .facts import SLOTS, Node

MIN_SIMILARITY = 0.4
CONTAINERS = frozenset({"condition", "loop", "try"})
# 区間の組み合わせがこれを超えたら、同じ shape か同じ子を持つ組だけを比べる
MAX_FUZZY_PAIRS = 40_000
# 移動の候補がこれを超える区間では移動を探さない（削除と追加として示す）
MAX_MOVE_CANDIDATES = 3_000


# 次の文へ必ず進まないと言える終了の書き出し。マクロの中の return などは条件付きかもしれないので含めない
_LEAVING = re.compile(r"(?:break|continue|return|throw|co_return|raise|goto)\b")


class _Info:
    __slots__ = ("hash", "size", "descendants")

    def __init__(self, hash_: str, size: int, descendants: Counter):
        self.hash = hash_
        self.size = size
        self.descendants = descendants


class Trees:
    """節ごとの部分木ハッシュなど。節は id() で引く。"""

    def __init__(self):
        self.info: dict[int, _Info] = {}

    def add(self, roots: list[Node]) -> None:
        order: list[Node] = []
        stack = list(roots)
        while stack:
            node = stack.pop()
            order.append(node)
            stack.extend(node.children)
        for node in reversed(order):  # 子が先
            digest = hashlib.sha1()
            digest.update(repr((node.kind, node.shape)).encode("utf-8", "replace"))
            size = 1
            descendants: Counter = Counter()
            for child in node.children:
                info = self.info[id(child)]
                digest.update(f"|{child.slot}:{info.hash}".encode())
                size += info.size
                descendants[info.hash] += 1
                descendants.update(info.descendants)
            self.info[id(node)] = _Info(digest.hexdigest(), size, descendants)

    def hash(self, node: Node) -> str:
        return self.info[id(node)].hash


def root_hashes(roots: list[Node]) -> tuple:
    trees = Trees()
    trees.add(roots)
    return tuple((n.slot, trees.hash(n)) for n in roots)


def _wraps(trees: Trees, outer: Node, inner: Node) -> bool:
    if outer.kind not in CONTAINERS:
        return False
    target = trees.hash(inner)
    return any(trees.hash(c) == target for c in outer.children)


def _target(node: Node) -> str:
    """「対象 = 値」の対象。＝がなければ空。"""
    head, separator, _ = node.text.partition(" = ")
    return head.strip() if separator else ""


def _similarity(trees: Trees, a: Node, b: Node, fuzzy: bool) -> float:
    if a.kind != b.kind or _wraps(trees, b, a) or _wraps(trees, a, b):
        return 0.0
    left, right = trees.info[id(a)], trees.info[id(b)]
    total = sum(left.descendants.values()) + sum(right.descendants.values())
    overlap = 2 * sum((left.descendants & right.descendants).values()) / total if total else 0.0
    same = a.shape == b.shape
    if not fuzzy and not same and not overlap:
        return 0.0
    ratio = SequenceMatcher(None, a.text, b.text, autojunk=False).ratio()
    if a.kind in ("declare", "assign") and _target(a) and _target(a) == _target(b):
        # 同じ変数への宣言・代入は、値が大きく変わっても同じ文の変更とみなす。値が近い相手ほど優先する
        ratio = max(ratio, 0.7 + 0.3 * ratio)
    return max(0.6 * ratio + 0.4 * same, 0.25 * ratio + 0.75 * overlap)


def _lcs(a: list[str], b: list[str]) -> list[tuple[int, int]]:
    head = 0
    while head < min(len(a), len(b)) and a[head] == b[head]:
        head += 1
    tail = 0
    while tail < min(len(a), len(b)) - head and a[-1 - tail] == b[-1 - tail]:
        tail += 1
    pairs = [(i, i) for i in range(head)]
    mid_a, mid_b = a[head:len(a) - tail], b[head:len(b) - tail]
    if mid_a and mid_b and len(mid_a) * len(mid_b) <= 4_000_000:
        table = [[0] * (len(mid_b) + 1) for _ in range(len(mid_a) + 1)]
        for i in range(len(mid_a) - 1, -1, -1):
            for j in range(len(mid_b) - 1, -1, -1):
                table[i][j] = (table[i + 1][j + 1] + 1 if mid_a[i] == mid_b[j]
                               else max(table[i + 1][j], table[i][j + 1]))
        i = j = 0
        while i < len(mid_a) and j < len(mid_b):
            if mid_a[i] == mid_b[j]:
                pairs.append((head + i, head + j))
                i, j = i + 1, j + 1
            elif table[i + 1][j] >= table[i][j + 1]:
                i += 1
            else:
                j += 1
    pairs.extend((len(a) - tail + k, len(b) - tail + k) for k in range(tail))
    return pairs


def _best_pairs(trees: Trees, a: list[Node], b: list[Node]) -> list[tuple[int, int]]:
    """順序を保つ組のうち、類似度の合計が最大になる対応。"""
    if not a or not b or len(a) * len(b) > 4_000_000:
        return []
    fuzzy = len(a) * len(b) <= MAX_FUZZY_PAIRS
    scores = [[_similarity(trees, x, y, fuzzy) for y in b] for x in a]
    table = [[0.0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) - 1, -1, -1):
        for j in range(len(b) - 1, -1, -1):
            best = max(table[i + 1][j], table[i][j + 1])
            if scores[i][j] >= MIN_SIMILARITY:
                best = max(best, table[i + 1][j + 1] + scores[i][j])
            table[i][j] = best
    pairs = []
    i = j = 0
    while i < len(a) and j < len(b):
        if scores[i][j] >= MIN_SIMILARITY and table[i][j] == table[i + 1][j + 1] + scores[i][j]:
            pairs.append((i, j))
            i, j = i + 1, j + 1
        elif table[i][j] == table[i + 1][j]:
            i += 1
        else:
            j += 1
    return pairs


def _align(trees: Trees, a: list[Node], b: list[Node]) -> list[tuple[Node | None, Node | None]]:
    anchors = _lcs([trees.hash(n) for n in a], [trees.hash(n) for n in b])
    result: list[tuple[Node | None, Node | None]] = []
    start_a = start_b = 0
    for end_a, end_b in [*anchors, (len(a), len(b))]:
        gap_a, gap_b = a[start_a:end_a], b[start_b:end_b]
        done_a = done_b = 0
        for i, j in [*_best_pairs(trees, gap_a, gap_b), (len(gap_a), len(gap_b))]:
            result.extend((n, None) for n in gap_a[done_a:i])
            result.extend((None, n) for n in gap_b[done_b:j])
            if i < len(gap_a):
                result.append((gap_a[i], gap_b[j]))
            done_a, done_b = i + 1, j + 1
        if end_a < len(a):
            result.append((a[end_a], b[end_b]))
        start_a, start_b = end_a + 1, end_b + 1
    return result


def _position(node: Node) -> dict:
    return {"line": node.line, "text": node.text}


def _slot_nodes(nodes: list[Node], slot: str) -> list[Node]:
    return [n for n in nodes if n.slot == slot]


def _entry(op: str, before: Node | None, after: Node | None, children: list, slot: str | None = None) -> dict:
    node = after or before
    return {"op": op, "kind": node.kind, "slot": slot or node.slot,
            "before": _position(before) if before else None,
            "after": _position(after) if after else None,
            "children": children}


def _move_candidates(trees: Trees, olds: list, news: list) -> list[tuple]:
    """囲みの子と相手側の単独の節で、内容が同じ組。olds・news は (並びの位置, 節)。

    戻り値は (旧の位置, 新の位置, 重み, 囲みの子, 相手)。単独の節の位置は (i, -1)、囲みの子は (i, k)。
    """
    found: list[tuple] = []
    for wrapping, outers, lone in ((True, news, olds), (False, olds, news)):
        by_hash: dict[str, list] = {}
        for index, node in lone:
            by_hash.setdefault(trees.hash(node), []).append((index, node))
        for index, outer in outers:
            if outer.kind not in CONTAINERS:
                continue
            for k, child in enumerate(outer.children):
                if child.slot == "lambda":  # 後で呼ばれる処理への出し入れは、囲みの追加・解除ではない
                    continue
                for other_index, other in by_hash.get(trees.hash(child), ()):
                    inner, whole = (index, k), (other_index, -1)
                    old_at, new_at = (whole, inner) if wrapping else (inner, whole)
                    found.append((old_at, new_at, trees.info[id(child)].size, child, other))
                    if len(found) > MAX_MOVE_CANDIDATES:
                        return []
    return found


def _ordered_moves(candidates: list[tuple]) -> list[tuple]:
    """旧側でも新側でも順序が保たれる移動のうち、移る文の数が最大の組み合わせ。

    節そのものが移動した囲みは、子を使った対応を同時に持てない。
    """
    candidates.sort(key=lambda c: (c[0], c[1]))
    total: list[int] = []
    previous: list[int] = []
    for i, (old_at, new_at, weight, _, _) in enumerate(candidates):
        best, link = 0, -1
        for j in range(i):
            old_before, new_before = candidates[j][0], candidates[j][1]
            if not (old_before < old_at and new_before < new_at) or total[j] <= best:
                continue
            # (i, -1) は (i, k) の直前に並ぶので、直前の 1 件だけを確かめれば足りる
            if any(a[0] == b[0] and a[1] < 0 <= b[1] for a, b in ((old_before, old_at), (new_before, new_at))):
                continue
            best, link = total[j], j
        total.append(best + weight)
        previous.append(link)
    result = []
    i = max(range(len(total)), key=total.__getitem__, default=-1)
    while i >= 0:
        result.append(candidates[i])
        i = previous[i]
    return result


def _find_moves(trees: Trees, alignment: list) -> dict[int, Node]:
    """囲みの追加・解除を探す。戻り値は {id(囲みの子): 相手の節}。

    対応済みの組をまたぐ移動は認めないので、組と組の間の区間ごとに探す。
    """
    partners: dict[int, Node] = {}
    olds: list = []
    news: list = []
    for index, (old, new) in enumerate([*alignment, (None, None)]):
        if old is not None and new is None:
            olds.append((index, old))
        elif new is not None and old is None:
            news.append((index, new))
        else:
            for _, _, _, child, other in _ordered_moves(_move_candidates(trees, olds, news)):
                partners[id(child)] = other
            olds, news = [], []
    return partners


def _in_both_orders(alignment: list, partners: dict) -> list:
    """移動を含む囲みを、移動した文のある位置に並べ直す（移動されて出さない組は落とす）。

    区間ごとに、旧側の順と新側の順の両方に合うように混ぜる。制約がなければ削除を先にする。
    """
    owner: dict[int, int] = {}  # 移動した節の id -> それを中に持つ囲みの、alignment 上の位置
    for index, (old, new) in enumerate(alignment):
        if old is None or new is None:
            for child in (old or new).children:
                if id(child) in partners:
                    owner[id(partners[id(child)])] = index
    result: list = []
    olds: list[int] = []
    news: list[int] = []
    for index, (old, new) in enumerate([*alignment, (None, None)]):
        if old is not None and new is None:
            olds.append(owner.get(id(old), index))
        elif new is not None and old is None:
            news.append(owner.get(id(new), index))
        else:
            in_new, done = set(news), set()
            i = j = 0
            while i < len(olds) or j < len(news):
                if i < len(olds) and olds[i] in done:
                    i += 1
                    continue
                if j < len(news) and news[j] in done:
                    j += 1
                    continue
                first = i < len(olds) and (olds[i] not in in_new or j >= len(news) or olds[i] == news[j])
                chosen = olds[i] if first else news[j]
                done.add(chosen)
                result.append(alignment[chosen])
            olds, news = [], []
            if index < len(alignment):
                result.append((old, new))
    return result


def _one_side(trees: Trees, node: Node, side: int, partners: dict, matched: list) -> dict:
    """side 0 は削除、1 は追加。移動してきた子は same にする。"""
    children = []
    for child in node.children:
        other = partners.get(id(child))
        if other is None:
            children.append(_one_side(trees, child, side, partners, matched))
        else:
            before, after = (other, child) if side == 1 else (child, other)
            matched.append((before, after))
            moved = _entry("same", before, after, _diff_children(trees, before, after, matched), slot=child.slot)
            moved["moved"] = True
            children.append(moved)
    op = "added" if side == 1 else "removed"
    return _entry(op, node if side == 0 else None, node if side == 1 else None, _fold(children))


def _diff_children(trees: Trees, before: Node, after: Node, matched: list) -> list:
    return _diff_lists(trees, before.children, after.children, matched)


def _diff_lists(trees: Trees, before: list[Node], after: list[Node], matched: list) -> list:
    result = []
    for slot in SLOTS:
        a, b = _slot_nodes(before, slot), _slot_nodes(after, slot)
        if not a and not b:
            continue
        alignment = _align(trees, a, b)
        partners = _find_moves(trees, alignment)
        entries = []
        for old, new in _in_both_orders(alignment, partners):
            if old is not None and new is not None:
                op = "same" if old.shape == new.shape else "changed"
                matched.append((old, new))
                entries.append(_entry(op, old, new, _diff_children(trees, old, new, matched)))
            elif old is not None:
                entries.append(_one_side(trees, old, 0, partners, matched))
            else:
                entries.append(_one_side(trees, new, 1, partners, matched))
        result.extend(_fold(entries))
    return result


def _unchanged(entry: dict) -> bool:
    if entry["op"] == "fold":
        return True
    return entry["op"] == "same" and not entry.get("moved") and all(_unchanged(c) for c in entry["children"])


def _count(entry: dict) -> int:
    if entry["op"] == "fold":
        return entry["count"]
    return 1 + sum(_count(c) for c in entry["children"])


def leaves(text: str) -> bool:
    """終了（kind が exit）の文が、必ず次へ進まない書き方か。"""
    return bool(_LEAVING.match(text))


def stays(entry: dict) -> bool:
    """変更がなくてもまとめない節か。まとめると、終了することが分からなくなる。"""
    return entry["op"] != "fold" and (entry["kind"] == "exit" or always_ends(entry))


def always_ends(entry: dict) -> bool:
    """この節の次へは進まないと言えるか。新旧のどちらにもある節に使う。"""
    if entry["op"] == "fold":
        return False
    if entry["kind"] == "exit":
        return all(leaves(entry[side]["text"]) for side in ("before", "after") if entry[side])
    children = entry.get("children") or []
    paths = {slot: [c for c in children if c.get("slot") == slot] for slot in SLOTS}
    if entry["kind"] == "condition":
        return all(paths[slot] and always_ends(paths[slot][-1]) for slot in ("then", "else"))
    if entry["kind"] == "try":
        return bool(paths["body"]) and always_ends(paths["body"][-1]) and all(
            c.get("children") and always_ends(c["children"][-1]) for c in paths["catch"])
    return False


def _fold(entries: list) -> list:
    """同じ slot で連続する、内側にも変更のない same を 2 件以上ならまとめる。必ず終了する節は残す。"""
    result: list = []
    run: list = []

    def flush():
        if len(run) >= 2:
            result.append({"op": "fold", "slot": run[0]["slot"], "count": sum(_count(e) for e in run)})
        else:
            result.extend(run)
        run.clear()

    for entry in entries:
        if entry["op"] != "fold" and _unchanged(entry) and not stays(entry):
            if run and run[0]["slot"] != entry["slot"]:
                flush()
            run.append(entry)
        else:
            flush()
            result.append(entry)
    flush()
    return result


def diff(before: list[Node], after: list[Node], matched: list | None = None) -> list:
    """根の節の列どうしを重ねた flow を返す。matched には、対応した節の組 (旧, 新) を畳む前に集める。"""
    trees = Trees()
    trees.add(before)
    trees.add(after)
    return _diff_lists(trees, before, after, [] if matched is None else matched)


def has_change(flow: list) -> bool:
    stack = list(flow)
    while stack:
        entry = stack.pop()
        if entry["op"] not in ("same", "fold"):
            return True
        stack.extend(entry.get("children", ()))
    return False
