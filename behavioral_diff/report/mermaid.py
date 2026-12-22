"""flow（新旧を重ねた文の木）を、PR コメントに置く Mermaid の図にする。

コメントは幅が狭いので、変更のない部分は1つにまとめ、変更と、そこへ至る条件だけを描く。
変更は省かない。描ききれないときは None を返し、呼び出し側が図のないことを書く。
文字列は信頼できない成果物から来るので、記号はすべて文字コードにして、図の文法やコードの囲みを壊せないようにする。
"""

from __future__ import annotations

import re
import unicodedata
from typing import NamedTuple

from ..core.treediff import always_ends, leaves, stays
from .behavior import SAME_TEXT
from .flowchart import OP, _ending, _may_fall, _size, _text, _uncountable, _wrap, truncated_same

MAX_FLOW = 2_000  # これより多い文の木は描かない
MAX_BOXES = 45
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
        plain = char.isalnum() or char in " (),=" or (char == "." and i and text[i - 1].isalpha())
        out.append(char if plain else f"#{ord(char)};")
    return "".join(out)


def _label(lines: list) -> str:
    return "<br>".join(_safe(line) for line in lines)


def _cut(text: str, limit: int = MAX_STATEMENT) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _lines(text: str, width: float) -> list:
    return ["".join(token for token, _ in line) for line in _wrap([(text, "")], width)]


def _statement(n: dict, width: float) -> list:
    if n["op"] != "changed":
        return _lines(_cut(_text(n)), width)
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


# ---- 図 ----------------------------------------------------------------

BOTH = frozenset({"before", "after"})
NEVER: frozenset = frozenset()
VERSIONS = {"added": frozenset({"after"}), "removed": frozenset({"before"})}  # その文がある版
CONTINUES = {frozenset({"before"}): "変更前は続く", frozenset({"after"}): "変更後は続く"}
MAYBE = "抜ける場合"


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
    """文ごとに箱を置き、下へ続く線（_Edge）の並びを返す。線は次の箱を置くときに引く。"""

    def __init__(self):
        self.lines: list = []
        self.classes: dict = {}
        self.count = 0
        self.breaks: list = []  # 囲んでいる繰り返し・分岐ごとの、break から出る線
        self.folds: list = []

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

    def sequence(self, nodes: list, into: list, rest: int | None, in_try: bool = False, parent: str = "",
                 op: str = "same") -> list:
        """並びを描き、下へ続く線を返す。rest は後に続く処理の件数（flowchart と同じ数え方）。"""
        after = [0] * (len(nodes) + 1)
        for i in range(len(nodes) - 1, -1, -1):
            after[i] = after[i + 1] + _size(nodes[i])
        i = 0
        while i < len(nodes):
            n = nodes[i]
            run = 1
            while self._plain(n) and i + run < len(nodes) and self._plain(nodes[i + run]) \
                    and nodes[i + run]["op"] == n["op"]:
                run += 1
            if run > 1:
                into = self.run(nodes[i:i + run], into)
            else:
                unsure = rest is None or _uncountable(nodes, i)
                into = self.one(n, into, None if unsure else rest + after[i + 1], in_try or parent == "try")
            i += run
        return into

    def cases(self, nodes: list, into: list, rest: int | None, in_try: bool, op: str) -> list:
        """分岐先の並び。「当てはまらない」線と、break がなく次の分岐先へ落ちる線を分ける。"""
        labels = [n for n in nodes if n.get("kind") == "case"]
        default = NEVER.union(*(_sides(n, _default) for n in labels))
        for i, n in enumerate(nodes):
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

    @staticmethod
    def _plain(n: dict) -> bool:
        """並べて1つの箱にできる、追加か削除の文。"""
        return n["op"] in ("added", "removed") and not n.get("children") and not n.get("moved") and n["kind"] not in (
            "exit", "condition", "loop", "switch", "case", "try")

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
            self.sequence(found, [_Edge(start)], None, True)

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
            ends = self.sequence(body, [_Edge(head, "", alive)], rest, in_try, "try", op)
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


def flow_chart(flow: list) -> str | None:
    """関数1つのフローチャート。変更がなければ空文字、描ききれなければ None。"""
    if not _within(flow, MAX_FLOW):
        return None
    try:
        nodes, found, _ = _prune(flow)
        if not found:
            return ""
        chart = _Chart()
        start = chart.put([], ["関数の始まり"], "pill", "fold")
        ends = chart.sequence(nodes, [_Edge(start)], 0)
        if _alive(ends):
            chart.put(ends, ["関数の終わり"], "pill", "fold")
        return chart.text()
    except (_TooLarge, RecursionError):
        return None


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
