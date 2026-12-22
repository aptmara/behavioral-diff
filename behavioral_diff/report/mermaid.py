"""flow（新旧を重ねた文の木）を、PR コメントに置く Mermaid の図にする。

コメントは幅が狭いので、変更のない部分は1つにまとめ、変更と、そこへ至る条件だけを描く。
大きい図や広い図は、入れ子の並びを別の図に切り出す（_Plan が場所を決め、_Chart が描く）。
変更は省かない。描ききれないときは None を返し、呼び出し側が図のないことを書く。
文字列は信頼できない成果物から来るので、記号はすべて文字コードにして、図の文法やコードの囲みを壊せないようにする。
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from typing import NamedTuple

from ..core.treediff import always_ends, leaves, stays
from .behavior import SAME_TEXT
from .flowchart import OP, _ending, _may_fall, _size, _text, _uncountable, _width, _wrap, guard_note, project, truncated_same

MAX_FLOW = 2_000  # これより多い文の木は描かない
MAX_BOXES = 45  # 1枚の箱の上限。超えると描かない
SPLIT_BOXES = 30  # これを超える図は分ける（始まりと終わりの箱を含む）
MAX_WIDTH = 1_040  # 見積もった幅がこれを超える図は分ける。目標の実際の幅は 1186px まで（超えると、図が 0.7 倍より小さく縮む）
WIDTHS = (MAX_WIDTH, 1.5 * MAX_WIDTH, float("inf"))  # 図が上限の枚数に収まらないときに順に試す
MAX_PARTS = 16  # 関数1つの図の上限
MIN_CHUNK = 8  # 箱を減らすために切り出すのは、これ以上の並びだけ。小さければ並びの途中で区切る
MAX_LINES = 8  # 1つの箱にまとめる文の数
MAX_STATEMENT = 90
MAX_CELLS = 120  # 変更マップに名前を出す関数の数
MAX_NAMES = 8  # 変更マップの1つの箱に出す名前の数
BOX, DIAMOND = 300, 200  # 折り返す幅（1文字 7.5）
CUT_NOTE = "（省略した部分が異なります）"

INIT = '%%{init: {"flowchart": {"wrappingWidth": 420, "nodeSpacing": 30, "rankSpacing": 32}}}%%'
STYLES = {"added": "fill:#dafbe1,stroke:#1a7f37,color:#1f2328,stroke-width:2px",
          "removed": "fill:#ffebe9,stroke:#cf222e,color:#1f2328,stroke-width:2px,stroke-dasharray:5 3",
          "changed": "fill:#fff8c5,stroke:#9a6700,color:#1f2328,stroke-width:2px",
          "moved": "fill:#ddf4ff,stroke:#0969da,color:#1f2328",
          "same": "fill:#ffffff,stroke:#818b98,color:#1f2328",
          "file": "fill:#f6f8fa,stroke:#d1d9e0,color:#1f2328",
          "fold": "fill:#f6f8fa,stroke:#d1d9e0,color:#59636e"}
SHAPES = {"box": ("[", "]"), "diamond": ("{", "}"), "hexagon": ("{{", "}}"), "pill": ("([", "])")}


class _TooLarge(Exception):
    pass


def _safe(text: str) -> str:
    """記号を Mermaid の文字コード（#番号;）にする。"""
    out = []
    for i, char in enumerate(text):
        if unicodedata.category(char)[0] == "C":
            # 見えない文字だけの違いが、同じ表示にならないようにする
            out.append(f"#12308;U+{ord(char):04X}#12309;".replace("+", "#43;"))
            continue
        plain = char.isalnum() or char in " (),=" or (char == "." and i and text[i - 1].isalpha()) or (
            char == "_" and i and text[i - 1].isalnum() and text[i + 1:i + 2].isalnum())
        out.append(char if plain else f"#{ord(char)};")
    return "".join(out)


def _label(lines: list) -> str:
    return "<br>".join(_safe(line) for line in lines)


def _cut(text: str, limit: int = MAX_STATEMENT) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


@lru_cache(maxsize=4096)  # 計画と描画で同じ文を折り返す
def _wrapped(text: str, width: float) -> tuple:
    return tuple("".join(token for token, _ in line) for line in _wrap([(text, "")], width))


def _lines(text: str, width: float) -> list:
    return list(_wrapped(text, width))


def _statement(n: dict, width: float) -> list:
    if n["op"] != "changed":
        note = guard_note(n)
        return _lines(_cut(_text(n)), width) + ([note] if note else [])
    before, after = n["before"]["text"], n["after"]["text"]
    if before == after:
        return _lines(_cut(after), width) + ["（省略された後半が異なります）" if truncated_same(before, after)
                                             else SAME_TEXT]
    old, new = _cut(before), _cut(after)
    note = [CUT_NOTE] if old == new else []
    return _lines(f"変更前: {old}", width) + _lines(f"変更後: {new}", width) + note


# ---- 変更のない部分をまとめる --------------------------------------------

def _touched(n: dict) -> bool:
    return n["op"] not in ("same", "fold") or bool(n.get("moved"))


def _prune(nodes: list) -> tuple[list, bool, int]:
    """(まとめた並び, 変更を含むか, 変更後の文の数)。"""
    out: list = []
    found, total = False, 0
    for n in nodes:
        kids, inside, count = _prune(n.get("children") or [])
        count = n["count"] if n["op"] == "fold" else count + (n["op"] != "removed")
        total += count
        if inside or _touched(n) or stays(n):
            out.append({**n, "children": kids})
            found = found or inside or _touched(n)
        elif out and out[-1]["op"] == "fold" and out[-1].get("slot") == n.get("slot"):
            out[-1] = {**out[-1], "count": out[-1]["count"] + count}
        else:
            out.append({"op": "fold", "slot": n.get("slot"), "count": count})
    return out, found, total


def _otherwise(n: dict) -> dict | None:
    """変更のない条件で、「いいえ」の先が1つの条件だけなら、その条件。else if の並びをまとめるのに使う。"""
    if n["op"] != "same" or n.get("kind") != "condition" or n.get("moved"):
        return None
    kids = n["children"]
    other = [c for c in kids if c.get("slot") == "else"]
    if any(c["op"] != "fold" for c in kids if c.get("slot") != "else") or len(other) != 1:
        return None
    return other[0] if other[0].get("kind") == "condition" else None


def _marked(nodes: list) -> list:
    """並びの中の、変更のある節。"""
    found, stack = [], list(nodes)
    while stack:
        n = stack.pop()
        if _touched(n):
            found.append(n)
        stack.extend(n.get("children") or [])
    return found


def _plain(n: dict) -> bool:
    """並べて1つの箱にできる、追加か削除の文。"""
    return n["op"] in ("added", "removed") and not n.get("children") and not n.get("moved") and n["kind"] not in (
        "exit", "condition", "loop", "switch", "case", "try")


def _run(nodes: list, i: int) -> int:
    """i 番目から、1つの箱にまとめる文の数。"""
    run = 1
    while _plain(nodes[i]) and i + run < len(nodes) and _plain(nodes[i + run]) and nodes[i + run]["op"] == nodes[i]["op"]:
        run += 1
    return run


# ---- どこで分けるか --------------------------------------------------------

GAP, LANE = 30, 50  # 枝の間と、枝を飛び越える線が使う幅（px）
STUB_WIDTH = 240
SHORT_SIDE = 120  # 箱1つで終了する枝が、後の処理の横で使う幅
OVERLAP = 0.8  # 分岐先は段がずれて重なるので、幅の和より狭い


_line_width = lru_cache(maxsize=4096)(_width)


def _box_width(lines: list) -> float:
    return min(420, max(map(_line_width, lines)) * 1.1) + 30


def _widths(items: list, cases: bool):
    """items の先頭から1つずつ増やしたときの幅。分岐先は横に、ほかは縦に並ぶ。

    縦の並びでも、繰り返しの中や終了する枝は、後の処理の横に並ぶので、その分を足す。
    """
    total = shift = 0
    for item in items:
        if cases:
            total += item.width
            yield total * OVERLAP
        else:
            total = max(total, shift + item.width)
            shift += item.side
            yield max(total, shift)


def _size_of(items: list, cases: bool) -> float:
    width = 0
    for width in _widths(items, cases):
        pass
    return width


def _least_boxes(nodes: list) -> int:
    """どう分けても必要な箱の数の下限。まとめられる文と else if の連なりは1つと数える。"""
    count, stack = 0, [nodes]
    while stack:
        entries = stack.pop()
        i = 0
        while i < len(entries):
            n = entries[i]
            run = _run(entries, i)
            i += run
            count += 1
            if run > 1 or n["op"] == "fold":
                continue
            while _otherwise(n) and _otherwise(_otherwise(n)):
                n = _otherwise(n)
            if n["kind"] == "switch":  # 分岐先の並びは、まとめずに1つずつ描く
                for c in n["children"]:
                    if c.get("slot") == "lambda" or c["op"] == "fold":
                        count += 1
                    else:
                        stack.append([c])
                continue
            slots: dict = {}
            for c in n["children"]:
                if n["kind"] != "exit" or c.get("slot") == "lambda":
                    key = c.get("slot") if c.get("slot") in ("lambda", "else", "catch") else ""
                    slots.setdefault(key, []).append(c)
            count += "lambda" in slots
            for key, kids in slots.items():
                stack += [[c] for c in kids] if key == "catch" and n["kind"] == "try" else [kids]
    return count


class _Slot:
    """切り出せる並び。boxes と width は、中を切り出した後の見積もり。"""

    def __init__(self, nodes: list, boxes: int, width: float, when: str, inside: str, is_lambda: bool = False):
        self.nodes, self.boxes, self.width = nodes, boxes, width
        self.when, self.inside, self.is_lambda = when, inside, is_lambda
        self.changed = bool(_marked(nodes))
        self.done = False
        self.ends = not is_lambda and always_ends(nodes[-1])
        self.deep = len(nodes) > 1 or bool(nodes[0].get("children"))


class _Item:
    """並びの中の1つの箱と、その下の並び。"""

    def __init__(self, first: dict, heads: int, head_width: float, slots: list, shape: str = ""):
        self.first, self.heads, self.head_width, self.slots, self.shape = first, heads, head_width, slots, shape
        self.measure()

    def measure(self):
        """中の並びを切り出したら、呼び直す。"""
        self.boxes = self.heads + sum(s.boxes for s in self.slots)
        self.width, self.side = self._measure_width(), self._measure_side()

    def _measure_side(self) -> float:
        """後の処理の横に並ぶ部分の幅。"""
        side = sum(s.width for s in self.slots if s.is_lambda)
        if self.shape == "loop":
            side += sum(s.width for s in self.slots if not s.is_lambda) + LANE
        elif self.shape == "condition":
            side += sum(s.width if s.deep and not s.done else SHORT_SIDE for s in self.slots if s.ends)
        return side

    def _measure_width(self) -> float:
        lambdas = sum(s.width + GAP for s in self.slots if s.is_lambda)
        widths = [s.width for s in self.slots if not s.is_lambda]
        if self.shape == "condition":
            total = sum(widths) + (GAP if len(widths) > 1 else LANE)
        elif self.shape == "loop":
            total = sum(widths) + 2 * LANE
        elif self.shape == "switch":
            total = sum(widths) * OVERLAP
        elif self.shape == "try":
            total = sum(widths) + GAP * max(0, len(widths) - 1)
        else:
            total = max(widths, default=0)
        return max(self.head_width, total) + lambdas


class _Plan:
    """箱の数と幅を木から見積もり、大きすぎる並びを切り出す場所を cuts に記録する。

    cuts は id(並びの始まりの節) -> (図の始まりの文, 見出しの文, ラムダか)。
    """

    def __init__(self, limit: float):
        self.cuts, self.limit = {}, limit
        self.narrowed = False  # 幅の目安で切り方を変えたか。変えていなければ、緩めても同じ
        self.pending = 0  # 区切ると決めて、まだ cuts に入れていない数

    def room_for_part(self):
        if len(self.cuts) + self.pending >= MAX_PARTS - 1:  # これ以上切り出すと、描くときに上限を超える
            raise _TooLarge

    def cut(self, item: _Item, slot: _Slot):
        self.room_for_part()
        self.cuts[id(slot.nodes[0])] = (slot.when, slot.inside, slot.is_lambda)
        slot.boxes, slot.width, slot.done = 1, STUB_WIDTH, True
        item.measure()

    def too_wide(self, width: float) -> bool:
        if width <= self.limit:
            return False
        self.narrowed = True
        return True

    def shrink(self, items: list, too_big, key: str, least: float) -> None:
        """too_big の間、切り出せる並びを、大きいものから切り出す。"""
        if not too_big():
            return
        found = [(item, s) for item in items for s in item.slots
                 if not s.done and s.changed and getattr(s, key) > least]
        for item, slot in sorted(found, key=lambda pair: getattr(pair[1], key), reverse=True):
            self.cut(item, slot)
            if not too_big():
                return

    def sequence(self, nodes: list, cases: bool = False) -> tuple[int, float]:
        """並びの (箱の数, 幅)。分岐先の並びは横に、ほかは縦に並ぶ。"""
        items, i = [], 0
        while i < len(nodes):
            run = _run(nodes, i)
            items.append(self.run(nodes[i:i + run]) if run > 1 else self.item(nodes[i]))
            i += run
        return self.fit(items, cases)

    def fit(self, items: list, cases: bool) -> tuple[int, float]:
        room = SPLIT_BOXES - 2  # 始まりと終わり（戻る）の箱の分

        def boxes() -> int:
            return sum(item.boxes for item in items)

        self.shrink(items, lambda: boxes() > room, "boxes", MIN_CHUNK - 1)
        # 分岐先は、中を切り出すより並びを区切るほうが先。切り出すのは、それだけで半分を超えるものだけ
        self.shrink(items, lambda: self.too_wide(_size_of(items, cases)), "width",
                    self.limit / 2 if cases else STUB_WIDTH)
        total, width = boxes(), _size_of(items, cases)
        if total <= room and not self.too_wide(width) or len(items) < 2:
            return total, width
        count, end, fitted = 0, 0, 0
        for item, wide in zip(items, _widths(items, cases)):
            count += item.boxes
            if end and (count > room - 1 or self.too_wide(wide + STUB_WIDTH if cases else wide)):
                break
            end, fitted = end + 1, wide
        if end >= len(items):
            return total, width
        tail = items[end:]
        nodes = [item.first for item in tail]
        self.room_for_part()
        self.pending += 1
        rest = _Slot(nodes, *self.fit(tail, cases), "続き", "続き")
        self.pending -= 1
        self.cuts[id(nodes[0])] = (rest.when, rest.inside, False)
        count = sum(item.boxes for item in items[:end])
        return count + 1, fitted + STUB_WIDTH if cases else max(fitted, STUB_WIDTH)

    def run(self, nodes: list) -> _Item:
        lines = [line for n in nodes[:MAX_LINES] for line in _lines(_cut(_text(n), 60), BOX)]
        return _Item(nodes[0], 1, _box_width(lines + ["【追加 100件】"]), [])

    def slot(self, nodes: list, when: str, inside: str) -> _Slot:
        return _Slot(nodes, *self.sequence(nodes), when, inside)

    def item(self, n: dict) -> _Item:
        item = self.shape(n)
        room = SPLIT_BOXES - 2
        self.shrink([item], lambda: item.boxes > room, "boxes", 1)
        self.shrink([item], lambda: self.too_wide(item.width), "width", STUB_WIDTH)
        return item

    def shape(self, n: dict) -> _Item:
        if n["op"] == "fold":
            return _Item(n, 1, _box_width([f"変更なし（{n['count']}件）"]), [])
        kind = n["kind"]
        name = f"『{_cut(_text(n), 30)}』"
        diamond = kind in ("condition", "switch")
        lines = _statement(n, DIAMOND if diamond else BOX)
        if diamond and len(lines) > 4:  # 描くときと同じく、長い条件は六角にする
            diamond, lines = False, _statement(n, BOX)
        width = _box_width(lines + ["【既存の処理】"])
        if diamond:  # ひし形は、行が増えると横にも広がる
            width += 25 * len(lines)
        elif kind in ("condition", "switch", "loop", "case"):
            width += 20 * len(lines)  # 六角は、高いほど斜めの辺が横に出る
        kids = [c for c in n["children"] if c.get("slot") != "lambda"]
        found = [c for c in n["children"] if c.get("slot") == "lambda"]
        heads, slots, shape = 1, [], ""
        if found:
            when = f"{name}の後で呼ばれる処理"
            slot = self.slot(found, when, f"{when}の中")
            slot.is_lambda = True
            heads += 1
            slots.append(slot)
        if kind == "exit":
            return _Item(n, heads, max(width, 260), slots)
        if _otherwise(n) and _otherwise(_otherwise(n)):
            link = n
            while _otherwise(link) and _otherwise(_otherwise(link)):
                link = _otherwise(link)
            last = self.item(_otherwise(link))
            return _Item(n, 2 + last.boxes, 2 * STUB_WIDTH + last.width, [])
        if kind == "condition":
            shape = "condition"
            for slot, label, part in (("then", "はい", [c for c in kids if c.get("slot") != "else"]),
                                      ("else", "いいえ", [c for c in kids if c.get("slot") == "else"])):
                if part:
                    slots.append(self.slot(part, f"{name}が「{label}」のとき", f"{name}の「{label}」の中"))
        elif kind == "loop" and kids:
            shape = "loop"
            slots.append(self.slot(kids, f"{name}を繰り返す間", f"{name}の繰り返しの中"))
        elif kind == "try":
            shape = "try"
            body = [c for c in kids if c.get("slot") != "catch"]
            if body:
                slots.append(self.slot(body, "例外を監視する処理", "例外を監視する処理の中"))
            slots += [self.slot([c], f"{name}で例外が起きたとき", "例外が起きたときの処理の中")
                      for c in kids if c.get("slot") == "catch"]
        elif kind == "switch" and kids:
            shape = "switch"
            items = [self.item(c) for c in kids]
            slot = _Slot(kids, *self.fit(items, True), f"{name}の分岐先", f"{name}の分岐先の中")
            slot.done = True  # 中の分岐先は fit で区切る
            slots.append(slot)
        elif kids:
            when = f"{name}に当てはまるとき" if kind == "case" else f"{name}の中"
            slots.append(self.slot(kids, when, f"{name}の中"))
        return _Item(n, heads, width, slots, shape)


# ---- 図 ----------------------------------------------------------------

BOTH = frozenset({"before", "after"})
NEVER: frozenset = frozenset()
VERSIONS = {"added": frozenset({"after"}), "removed": frozenset({"before"})}  # その文がある版
CONTINUES = {frozenset({"before"}): "変更前は続く", frozenset({"after"}): "変更後は続く"}
MAYBE = "抜ける場合"
# 切り出した図から、後の処理へ進まずに出る方法と、箱に書く文（_ending の言い方に合わせる）
WAY_TEXT = {"function": "この中で終了", "continue": "次の繰り返しへ", "throw": "例外を投げる", "goto": "指定の場所へ移る"}
NO_WAY_TEXT = "この後の処理へは進まない"


class _Edge(NamedTuple):
    """箱から下へ出る線。alive はその線を通る版で、空なら次の処理をどちらの版も通らない。"""
    name: str
    text: str = ""
    alive: frozenset = BOTH
    dotted: bool = False


def _versions(n: dict) -> frozenset:
    return VERSIONS.get(n["op"], BOTH)


def _sides(n: dict, test) -> frozenset:
    """n の文が test に当てはまる版。"""
    return frozenset(side for side in _versions(n) if n[side] and test(n[side]["text"]))


def _way(text: str, caught: bool) -> str:
    """終了の文の抜け方。caught は、同じ関数の try の中か。"""
    for word, way in (("break", "break"), ("continue", "continue"), ("goto", "goto")):
        if text.startswith(word):
            return way
    return "throw" if caught and text.startswith(("throw", "raise")) else "function"


def _ways(nodes: list, side: str, caught: bool) -> tuple[bool, set]:
    """1つの版（project した木）の並びの (下へ進むか, 届く終了の抜け方)。"""
    found: set = set()
    for n in nodes:
        if n["op"] == "fold":
            continue
        kind, kids = n["kind"], [c for c in n.get("children") or [] if c.get("slot") != "lambda"]
        if kind == "exit":
            if leaves(n[side]["text"]):
                return False, found | {_way(n[side]["text"], caught)}
            continue
        if kind == "loop":  # 中の break と continue は、この繰り返しが受け止める
            found |= _ways(kids, side, caught)[1] - {"break", "continue"}
            continue
        if kind == "case":  # 切り出した分岐先の並びは、どれからも始まる
            found |= _ways(kids, side, caught)[1]
            continue
        if kind == "switch":
            paths = [_ways(c["children"] if c.get("kind") == "case" else [c], side, caught) for c in kids]
            found |= set().union(*(ways for _, ways in paths)) - {"break"}
            if any(c.get("kind") == "case" and _default(c[side]["text"]) for c in kids) and not paths[-1][0] \
                    and not any("break" in ways for _, ways in paths):
                return False, found
            continue
        if kind == "condition":
            paths = [_ways([c for c in kids if (c.get("slot") == "else") == other], side, caught)
                     for other in (False, True)]
        elif kind == "try":
            body = _ways([c for c in kids if c.get("slot") != "catch"], side, True)
            paths = [(body[0], body[1] - {"throw"})]  # catch が受け止める
            paths += [_ways(c.get("children") or [], side, caught) for c in kids if c.get("slot") == "catch"]
        elif kids:
            paths = [_ways(kids, side, caught)]
        else:
            continue
        found |= set().union(*(ways for _, ways in paths))
        if not any(falls for falls, _ in paths):
            return False, found
    return True, found


def _default(text: str) -> bool:
    return text.rstrip(": ") == "default"


def _alive(edges: list) -> frozenset:
    return NEVER.union(*(e.alive for e in edges))


def _entering(into: list) -> frozenset:
    """into から箱へ入る版。まとめた処理から抜けるか分からないときは、両方が通りうるものとする。"""
    return _alive(into) or (BOTH if into and into[-1].text == MAYBE else NEVER)


def _unwrapped_ends(n: dict) -> bool:
    """囲みがない側の版で、中にあった既存の処理が終了していたか。"""
    return any(always_ends(c) if c.get("moved") else c["op"] == n["op"] and _unwrapped_ends(c)
               for c in n.get("children") or [] if c.get("slot") != "lambda")


def _bypass(head: str, outs: list, gone: frozenset) -> list:
    """囲みがない版は、囲みを通らずに次へ進む。ほかに線があれば、その線に含める。"""
    for i, e in enumerate(outs):
        if gone and e.alive:
            return [*outs[:i], e._replace(alive=e.alive | gone), *outs[i + 1:]]
    return outs + ([_Edge(head, CONTINUES[gone], gone, True)] if gone in CONTINUES else [])


class _Chart:
    """文ごとに箱を置き、下へ続く線（_Edge）の並びを返す。線は次の箱を置くときに引く。

    cuts にある節から後ろの並びは別の図に描き、ここには箱を1つ置く。parts は図の列で、全部の図が共有する。
    """

    def __init__(self, cuts: dict | None = None, parts: list | None = None, number: int = 1, skip: int = 0):
        self.cuts, self.parts = cuts or {}, [None] if parts is None else parts
        self.number, self.skip = number, skip  # skip は、この図の始まりの節（もう一度は切り出さない）
        self.lines: list = []
        self.classes: dict = {}
        self.count = 0
        self.breaks: list = []  # 囲んでいる繰り返し・分岐ごとの、break から出る線
        self.folds: list = []
        self.tries: frozenset = NEVER  # try の中にいる版

    def put(self, into: list, lines: list, shape: str, css: str) -> str:
        self.count += 1
        if self.count > MAX_BOXES:
            raise _TooLarge
        name = f"n{self.count}"
        left, right = SHAPES[shape]
        self.lines.append(f'{name}{left}"{_label(lines)}"{right}')
        self.classes.setdefault(css, []).append(name)
        # どの版も通らない処理も、位置が分かるように最後の線だけは引く
        for edge in [e for e in into if e.alive] or into[-1:]:
            self.link(edge, name)
        return name

    def link(self, edge: _Edge, name: str):
        arrow = "-.->" if edge.dotted else "-->"
        self.lines.append(f'{edge.name} {arrow}|"{_safe(edge.text)}"| {name}' if edge.text
                          else f"{edge.name} {arrow} {name}")

    def node(self, n: dict, into: list, lines: list, shape: str) -> str:
        css = "moved" if n.get("moved") else n["op"]
        tag = "既存の処理" if n.get("moved") else OP.get(n["op"], "")
        return self.put(into, ([f"【{tag}】"] if tag else []) + lines, shape, css)

    def cut(self, n: dict, tail: list, into: list, draw) -> list:
        """tail を別の図に draw で描き、ここには箱を1つ置く。下へ続く線は、描いた結果から作る。"""
        start_text, _, is_lambda = self.cuts[id(n)]
        if len(self.parts) == MAX_PARTS:
            raise _TooLarge
        number = len(self.parts) + 1
        self.parts.append(None)
        alive = _entering(into)
        sub = _Chart(self.cuts, self.parts, number, id(n))
        sub.tries = self.tries
        if self.breaks:  # 中の break は、この図の囲みの外へ出る
            sub.breaks = [[]]
        start = sub.put([], _lines(f"図{self.number}の{start_text}", BOX), "pill", "fold")
        ends = draw(sub, [_Edge(start, "", alive)])
        jumps = sub.breaks.pop() if sub.breaks else []
        if jumps:
            sub.put(jumps, ["繰り返し（分岐）を抜ける"], "pill", "fold")
        if not is_lambda and _entering(ends):
            sub.put(ends, [f"図{self.number}に戻る"], "pill", "fold")
        heading = self.cuts[id(n)][1]
        self.parts[number - 1] = (sub.text(), f"図{self.number}の{heading}")

        touched = _marked(tail)
        moved = sum(t["op"] == "same" for t in touched)  # 移動しただけの既存の文
        counts = [f"{name} {count}件" for name, count in
                  (("変更した文", len(touched) - moved), ("囲みが変わった既存の処理", moved)) if count]
        if len(counts) > 1:
            lines = [f"変更あり（{counts[0]}、", f"{counts[1]}）"]
        else:
            lines = [f"変更あり（{counts[0]}）"] if counts else []
        lines.append(f"図{number}に続く")
        out = _alive(ends)
        ways = set() if out or is_lambda else {way for side in alive
                                               for way in _ways(project(tail, side), side, side in self.tries)[1]} - {"break"}
        if not out and not jumps and not is_lambda and alive:
            lines.append(f"■ {WAY_TEXT[ways.pop()] if len(ways) == 1 else NO_WAY_TEXT}")
        colors = {"moved" if t.get("moved") else t["op"] for t in touched}
        head = self.put(into, lines, "box", colors.pop() if len(colors) == 1 else "changed" if colors else "fold")
        if sub.folds:  # 切り出した中のまとめた処理にも、break があるかもしれない
            self.folds.append(head)
        if jumps:
            self.breaks[-1].append(self.jump(head, jumps, ends, alive, bool(ways)))
        if not out:
            maybe = bool(ends) and ends[-1].text == MAYBE
            return [_Edge(head, MAYBE if maybe else "通らない", NEVER, True)]
        if out == alive or out == BOTH:
            return [_Edge(head, "", out)]
        return [_Edge(head, CONTINUES[out], out, True)]

    @staticmethod
    def jump(head: str, jumps: list, ends: list, alive: frozenset, other_ways: bool) -> _Edge:
        """切り出した図の中の break を、箱から出す線にする。"""
        jumped = _alive(jumps)
        if all(e.text == MAYBE for e in jumps):
            return _Edge(head, MAYBE, jumped)
        if jumped and jumped < alive:  # 片方の版だけが抜ける
            return _Edge(head, f"{'変更前' if 'before' in jumped else '変更後'}は途中で抜ける", jumped, True)
        sure = not _alive(ends) and not other_ways and all(e.text != MAYBE for e in jumps + ends)
        return _Edge(head, "繰り返し・分岐を抜ける" if sure else "途中で抜ける場合", jumped)

    def cutting(self, n: dict) -> bool:
        return id(n) in self.cuts and id(n) != self.skip

    def sequence(self, nodes: list, into: list, rest: int | None, in_try: bool = False, parent: str = "",
                 op: str = "same", start: int = 0) -> list:
        """並びの start 番目から後ろを描き、下へ続く線を返す。rest は後に続く処理の件数（flowchart と同じ数え方）。"""
        after = [0] * (len(nodes) + 1)
        for i in range(len(nodes) - 1, -1, -1):
            after[i] = after[i + 1] + _size(nodes[i])
        i = start
        while i < len(nodes):
            n = nodes[i]
            if self.cutting(n):
                return self.cut(n, nodes[i:], into, lambda sub, entry: sub.sequence(
                    nodes, entry, rest, in_try, parent, op, i))
            run = _run(nodes, i)
            if run > 1:
                into = self.run(nodes[i:i + run], into)
            else:
                unsure = rest is None or _uncountable(nodes, i)
                into = self.one(n, into, None if unsure else rest + after[i + 1], in_try or parent == "try")
            i += run
        return into

    def cases(self, nodes: list, into: list, rest: int | None, in_try: bool, op: str, start: int = 0) -> list:
        """分岐先の並び。「当てはまらない」線と、break がなく次の分岐先へ落ちる線を分ける。"""
        labels = [n for n in nodes if n.get("kind") == "case"]
        default = NEVER.union(*(_sides(n, _default) for n in labels))
        for i in range(start, len(nodes)):
            n = nodes[i]
            if self.cutting(n):
                return self.cut(n, nodes[i:], into, lambda sub, entry: sub.cases(nodes, entry, rest, in_try, op, i))
            last = i + 1 == len(nodes)
            left = None if not last and _may_fall(n, op) else rest
            if n.get("kind") != "case":
                alive = _alive(into) or BOTH
                into = self.one(n, into, left, in_try)
                if n["op"] == "fold" and not last:  # まとめた分岐先の中で break することがある
                    self.breaks[-1].append(_Edge(into[0].name, MAYBE, alive))
                continue
            alive = _alive(into)
            head = self.node(n, into, _statement(n, BOX), "hexagon")
            kids = [c for c in n["children"] if c.get("slot") != "lambda"]
            self.lambdas(n, head)
            ends = self.sequence(kids, [_Edge(head, "当てはまる", alive & _versions(n))], left, in_try, "", n["op"])
            if not last:
                ends = [e if e.text and kids else e._replace(text="次の分岐先へ") for e in ends if e.alive]
                into = ends + [_Edge(head, "", alive)]
                continue
            missed = alive - default
            into = ends + [_Edge(head, CONTINUES[missed] if default & alive else "", missed, bool(default & alive))] \
                if missed else ends
        return into

    def run(self, nodes: list, into: list) -> list:
        lines = [line for n in nodes[:MAX_LINES] for line in _lines(_cut(_text(n), 60), BOX)]
        if len(nodes) > MAX_LINES:
            lines.append(f"ほか{len(nodes) - MAX_LINES}件")
        tag = f"【{OP[nodes[0]['op']]} {len(nodes)}件】"
        return [_Edge(self.put(into, [tag] + lines, "box", nodes[0]["op"]), "", _entering(into))]

    def lambdas(self, n: dict, head: str):
        """呼ばれる時期が分からないので、流れには戻さない。"""
        found = [c for c in n["children"] if c.get("slot") == "lambda"]
        if found:
            start = self.put([_Edge(head, dotted=True)], ["後で呼ばれる処理（ラムダ）"], "pill", "fold")
            tries, self.tries = self.tries, BOTH  # ラムダの中は、例外を受け止める側があるものとする
            self.sequence(found, [_Edge(start)], None, True)
            self.tries = tries

    def one(self, n: dict, into: list, rest: int | None, in_try: bool) -> list:
        alive = _entering(into)
        if n["op"] == "fold":
            self.folds.append(self.put(into, [f"変更なし（{n['count']}件）"], "box", "fold"))
            return [_Edge(self.folds[-1], "", alive)]
        kind, op = n["kind"], n["op"]
        kids = [c for c in n["children"] if c.get("slot") != "lambda"]
        if kind == "exit":
            return self.exit(n, into, alive, rest, in_try)
        if kind == "try":
            head = self.node(n, into, ["例外を監視する処理"], "box")
        elif _otherwise(n) and _otherwise(_otherwise(n)):
            return self.chain(n, into, alive, rest, in_try)
        else:
            shape = {"condition": "diamond", "switch": "diamond", "loop": "hexagon", "case": "hexagon"}.get(kind, "box")
            lines = _statement(n, DIAMOND if shape == "diamond" else BOX)
            if shape == "diamond" and len(lines) > 4:  # 長い条件は、ひし形だと大きくなりすぎる
                shape, lines = "hexagon", _statement(n, BOX)
            head = self.node(n, into, lines, shape)
        self.lambdas(n, head)
        inside = alive & _versions(n)
        gone = NEVER if _unwrapped_ends(n) else alive - _versions(n)  # 囲みを通らずに次へ進む版
        if kind == "condition":
            then = [c for c in kids if c.get("slot") != "else"]
            other = [c for c in kids if c.get("slot") == "else"]
            ends = self.sequence(then, [_Edge(head, "はい", inside)], rest, in_try, "", op)
            if other:
                ends = ends + self.sequence(other, [_Edge(head, "いいえ", inside)], rest, in_try, "", op)
                return _bypass(head, ends, gone)
            return ends + [self.otherwise(head, "いいえ", n, inside | gone, alive)]
        if kind in ("loop", "switch"):
            self.breaks.append([])
            folds = len(self.folds)
        if kind == "loop":
            for edge in self.sequence(kids, [_Edge(head, "繰り返す間", inside)], None, in_try, "loop", op) if kids else ():
                if edge.alive:
                    self.link(edge._replace(text=edge.text or "次の回へ"), head)
            return [self.otherwise(head, "終わったら", n, inside | gone, alive)] + self.breaks.pop()
        if kind == "switch":
            ends = self.cases(kids, [_Edge(head, "", alive)], rest, in_try, op) + self.breaks.pop()
            if not _alive(ends) and len(self.folds) > folds:  # まとめた処理の中に break があるかは分からない
                ends.append(_Edge(self.folds[-1], MAYBE, NEVER, True))
            return ends
        if kind == "try":
            body = [c for c in kids if c.get("slot") != "catch"]
            tries, self.tries = self.tries, self.tries | _versions(n)
            ends = self.sequence(body, [_Edge(head, "", alive)], rest, in_try, "try", op)
            self.tries = tries
            for c in kids:
                if c.get("slot") == "catch":
                    ends = ends + self.sequence([c], [_Edge(head, "例外が起きたとき", inside & _versions(c))],
                                                rest, in_try, "", op)
            return ends
        return self.sequence(kids, [_Edge(head, "", alive)], rest, in_try, kind, op)

    @staticmethod
    def otherwise(head: str, text: str, n: dict, alive: frozenset, entering: frozenset) -> _Edge:
        """条件や繰り返しを通らない線。囲みがない版で終了していたなら、囲みがある版だけの線と分かるようにする。"""
        if alive == entering or not alive:
            return _Edge(head, text, alive)
        return _Edge(head, f"{'変更後' if 'after' in alive else '変更前'}: {text}", alive, True)

    def exit(self, n: dict, into: list, alive: frozenset, rest: int | None, in_try: bool) -> list:
        head = self.node(n, into, _statement(n, BOX) + [f"■ {_ending(n, rest, in_try)}"], "pill")
        self.lambdas(n, head)
        left = _sides(n, leaves)
        if not left:
            return [_Edge(head, "終了しなければ", alive)]
        jump = alive & _sides(n, lambda text: leaves(text) and text.startswith("break"))
        if jump and self.breaks:
            self.breaks[-1].append(_Edge(head, "", jump))
        alive = alive - left
        return [_Edge(head, CONTINUES.get(alive, "通らない"), alive, True)]

    def chain(self, n: dict, into: list, alive: frozenset, rest: int | None, in_try: bool) -> list:
        """変更のない else if の並びを、1つにまとめる。"""
        texts, count = [], 0
        while True:
            texts.append(_cut(_text(n), 40))
            count += sum(c["count"] for c in n["children"] if c.get("slot") != "else")
            following = _otherwise(n)
            if not following or not _otherwise(following):
                break
            n = following
        last = _otherwise(n)
        shown = [line for text in texts[:2] for line in _lines(text, DIAMOND)]
        more = [f"など {len(texts)}個の条件"] if len(texts) > 2 else [f"の{len(texts)}個の条件"]
        head = self.put(into, shown + more, "hexagon", "same")
        matched = _Edge(head, "どれかに当てはまる", alive)
        if count:
            self.folds.append(self.put([matched], [f"変更なし（{count}件）"], "box", "fold"))
            matched = _Edge(self.folds[-1], "", alive)
        return [matched] + self.one(last, [_Edge(head, "どれにも当てはまらない", alive)], rest, in_try)

    def text(self) -> str:
        used = [f"classDef {css} {STYLES[css]}" for css in self.classes]
        marks = [f"class {','.join(names)} {css}" for css, names in self.classes.items()]
        return "\n".join(["```mermaid", INIT, "flowchart TD", *self.lines, *used, *marks, "```"])


def _within(flow: list, limit: int) -> bool:
    stack, count = list(flow), 0
    while stack:
        count += 1
        if count > limit:
            return False
        stack.extend(stack.pop().get("children") or [])
    return True


def changes_flow(flow: list) -> bool:
    stack = list(flow)
    while stack:
        n = stack.pop()
        if _touched(n):
            return True
        stack.extend(n.get("children") or [])
    return False


class Part(NamedTuple):
    chart: str
    where: str  # どの図のどの文の中か。1枚目は空


def flow_chart(flow: list) -> list | None:
    """関数1つのフローチャート（Part の列）。変更がなければ空の列、描ききれなければ None。"""
    if not _within(flow, MAX_FLOW):
        return None
    try:
        nodes, found, _ = _prune(flow)
        if not found:
            return []
        if _least_boxes(nodes) > MAX_PARTS * MAX_BOXES:
            return None
        # 幅を守ると図が増えすぎるときは、幅の目安を緩める。読みにくくても、描かないよりよい
        for width in WIDTHS:
            plan = _Plan(width)
            try:
                return _draw(nodes, plan)
            except _TooLarge:
                if not plan.narrowed:  # 箱の数で収まらない
                    break
    except RecursionError:
        pass
    return None


def _draw(nodes: list, plan: _Plan) -> list:
    plan.sequence(nodes)
    chart = _Chart(plan.cuts)
    start = chart.put([], ["関数の始まり"], "pill", "fold")
    ends = chart.sequence(nodes, [_Edge(start)], 0)
    if _alive(ends):
        chart.put(ends, ["関数の終わり"], "pill", "fold")
    chart.parts[0] = (chart.text(), "")
    return [Part(*part) for part in chart.parts]


def change_map(functions: list, cells: int = MAX_CELLS) -> tuple[str, int]:
    """ファイルごとに、変更・新規・削除した関数の名前を並べた図と、載せきれなかった関数の数。"""
    tags = {"changed": "変更", "added": "新規", "removed": "削除"}
    files: dict = {}
    # 載せきれないときに、既存の関数の変更が先に残るようにする
    for f in sorted(functions, key=lambda f: f["match"] in ("added", "removed"))[:cells]:
        css = f["match"] if f["match"] in ("added", "removed") else "changed"
        side = f.get("before") if css == "removed" else f.get("after") or f.get("before")
        files.setdefault((side or {}).get("path", ""), {}).setdefault(css, []).append(f["short_name"])
    lines, classes, count = [], {}, 0
    for i, (path, kinds) in enumerate(reversed(files.items())):  # 線のない箱は、下から順に置かれる
        lines += [f'subgraph f{i}["{_label(_lines(_cut(path, 120), 2 * BOX))}"]', "direction TB"]
        classes.setdefault("file", []).append(f"f{i}")
        for css, names in kinds.items():
            count += 1
            shown = [f"【{tags[css]} {len(names)}】"] + [line for name in names[:MAX_NAMES] for line in _lines(_cut(name), BOX)]
            if len(names) > MAX_NAMES:
                shown.append(f"ほか{len(names) - MAX_NAMES}件")
            lines.append(f'm{count}["{_label(shown)}"]')
            classes.setdefault(css, []).append(f"m{count}")
        lines.append("end")
    used = [f"classDef {css} {STYLES[css]}" for css in classes]
    marks = [f"class {','.join(names)} {css}" for css, names in classes.items()]
    text = "\n".join(["```mermaid", INIT, "flowchart LR", *lines, *used, *marks, "```"])
    return text, max(0, len(functions) - cells)
