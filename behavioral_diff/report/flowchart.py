"""flow（新旧を重ねた文の木）を、SVGのフローチャートにする。

幹（x=0）を上から下へ進み、条件はひし形で「はい」を右へ分ける。分かれた経路は矢印で幹へ戻るか、終了の印で止まる。
文字幅は等幅フォントとして見積もるので、ブラウザでの計測もスクリプトも要らない。
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from html import escape

from ..core.treediff import leaves, stays

OP = {"added": "追加", "removed": "削除", "changed": "変更"}
CHAR, LINE, HEAD, GAP = 7.5, 17, 18, 28
BOX, DIAMOND = 236, 244


def truncated_same(before: str, after: str) -> bool:
    """200 文字で省略したため、新旧が同じ表示になっているか。"""
    return before == after and len(after) >= 200 and after.endswith("…")


TRUNCATED_NOTE = "（省略された後半が異なります）"
# 欠落ではなく、流れの図を作れなかっただけの警告
NOTICE_KINDS = frozenset({"context_failed"})


def guard_note(entry: dict) -> str:
    """削除された文が、ほかのビルドに #if で残っているときの言い方。なければ空。"""
    condition = entry.get("guard")
    if not isinstance(condition, str) or not condition:
        return ""
    condition = " ".join(condition.split()).replace("`", "'")
    return f"{condition if len(condition) <= 60 else condition[:59] + '…'} のビルドだけに"


@dataclass
class Block:
    """幹を x=0、入口を y=0 とした図の一部。left と right は幹からの広がり。"""
    svg: str
    left: float
    right: float
    height: float
    alive: bool = True  # 下へ続くか


def views(flow: list) -> list[tuple[str, str]]:
    """(見出し, SVG)。新旧を重ねた図と、それぞれの版だけの図。"""
    return [("差分を重ねる", chart(flow, "差分")),
            ("変更後だけ", chart(project(flow, "after"), "変更後")),
            ("変更前だけ", chart(project(flow, "before"), "変更前", None))]


def project(flow: list, side: str) -> list:
    """片方の版にある文だけの木。消えた囲みの中に残る文は、囲みの位置へ出す。"""
    gone = "removed" if side == "after" else "added"
    out = []

    def put(n):
        if n["op"] == "fold" and out and out[-1]["op"] == "fold" and out[-1].get("slot") == n.get("slot"):
            out[-1] = {**out[-1], "count": out[-1]["count"] + n["count"]}
        else:
            out.append(n)

    for n in flow:
        if n["op"] == "fold":
            put(n)
            continue
        kids = project(n.get("children") or [], side)
        if n["op"] == gone:
            for kid in kids:
                put({**kid, "slot": n["slot"]})
        elif n["op"] == "changed":
            put({**n, side: n[side], "only": side, "children": kids})
        else:
            put({**n, "only": side, "moved": n.get("moved") and side == "after", "children": kids})
    return out


def chart(flow: list, name: str = "差分", rest: int | None = 0) -> str:
    body = _sequence(flow, rest)
    parts = [_pill(0, 0, "関数の始まり", "cap"), _at(0, 28, body.svg)]
    height = 28 + body.height
    if body.alive:
        parts += [_arrow([(0, height), (0, height + GAP)]), _pill(0, height + GAP, "関数の終わり", "cap")]
        height += GAP + 28
    left, right = max(body.left, BOX / 2) + 6, max(body.right, BOX / 2) + 6
    width, height = round(left + right), round(height + 4)
    return (f'<svg class="chart{" single" if rest is None else ""}" role="img" aria-label="処理の流れ（{name}）" width="{width}" height="{height}" '
            f'viewBox="{-left:.0f} -2 {width} {height}">{"".join(parts)}</svg>')


# ---- 並びと文 ----------------------------------------------------------

def _sequence(nodes: list, rest: int | None = 0, in_try: bool = False, parent: str = "", op: str = "same") -> Block:
    """rest は、この並びの後に続く（変更後の）処理の件数。正確に数えられないときは None。

    parent と op は、この並びを持つ文の種類と扱い。
    """
    parts, left, right, y = [], 0.0, 0.0, 0.0
    alive = True
    for i, n in enumerate(nodes):
        following = nodes[i + 1:]
        inside_try = in_try
        if parent == "switch":  # 並んでいる分岐先は数えない。次へ続く分岐先の中では件数を出さない
            after = None if following and _may_fall(n, op) else rest
        else:
            if parent == "try":
                inside_try = True
            unsure = rest is None or _uncountable(nodes, i)
            after = None if unsure else rest + sum(map(_size, following))
        block = _node(n, after, inside_try, parent)
        parts += [_arrow([(0, y), (0, y + GAP)], n["op"]), _at(0, y + GAP, block.svg)]
        y += GAP + block.height
        left, right = max(left, block.left), max(right, block.right)
        if n["op"] != "removed" or op == "removed":  # 削除された終了の先へは、変更後は進む
            alive = block.alive
    return Block("".join(parts), left, right, y, alive)


def _node(n: dict, rest: int | None, in_try: bool, parent: str) -> Block:
    if n["op"] == "fold":
        text = f'変更なし（{n["count"]}件省略）'
        return Block(f'<g class="n fold"><rect x="-84" y="0" width="168" height="28" rx="4"/>'
                     f'<text class="note" x="0" y="19" text-anchor="middle">{text}</text></g>', 84, 84, 28)
    kind = n["kind"]
    children = n.get("children") or []
    kids = [c for c in children if c.get("slot") != "lambda"]
    lambdas = [c for c in children if c.get("slot") == "lambda"]
    if kind == "exit":
        head = _exit(n, rest, in_try)
    elif kind in ("condition", "switch"):
        head = _diamond(n)
    elif kind in ("loop", "case"):
        head = _shape(n, "hexagon")
    elif kind == "try":
        head = Block("", 0, 0, 0)
    else:
        head = _shape(n, "box")
    if lambdas:  # 呼ばれる時期が分からないので、流れにはつながず左に置く。件数も数えない
        side = _frame(_sequence(lambdas, None, True), "後で呼ばれる処理（ラムダ）", n["op"])
        x, bottom = -(head.left + 30 + side.right), head.height
        line = _line([(-head.left, 22), (x + side.right, 22)], "aside")
        head = Block(head.svg + line + _at(x, 0, side.svg), side.left - x, head.right,
                     max(head.height, side.height), head.alive)
        if head.alive and head.height > bottom:
            head.svg += _line([(0, bottom), (0, head.height)])
    if not kids:
        return head
    if kind == "condition":
        then = [c for c in kids if c.get("slot") != "else"]
        other = [c for c in kids if c.get("slot") == "else"]
        return _branch(n, head, then, other, rest, in_try)
    if kind == "loop":  # 途中で終了すると残りの回も通らないので、件数は数えない
        return _loop(n, head, kids, in_try)
    if kind == "case":
        return _branch(n, head, kids, [], rest, in_try, parent == "switch")
    if kind == "switch":
        body = _sequence(kids, rest, in_try, "switch", n["op"])
        return _below(head, body)
    if kind == "try":
        return _try(n, kids, rest, in_try)
    body = _frame(_sequence(kids, rest, in_try, kind, n["op"]), "中の処理", n["op"])
    return _below(head, Block(_arrow([(0, 0), (0, GAP)], n["op"]) + _at(0, GAP, body.svg),
                              body.left, body.right, body.height + GAP, body.alive))


def _below(head: Block, body: Block) -> Block:
    return Block(head.svg + _at(0, head.height, body.svg), max(head.left, body.left), max(head.right, body.right),
                 head.height + body.height, body.alive)


def _branch(n: dict, head: Block, then: list, other: list, rest, in_try, case: bool = False) -> Block:
    yes, no = ("当てはまる", "") if n["kind"] == "case" else ("はい", "いいえ")
    if not then:  # 「いいえ」にだけ処理がある
        then, other, yes, no = other, [], no, yes
    op = n["op"]
    side, down = _sequence(then, rest, in_try, "", op), _sequence(other, rest, in_try, "", op)
    half, tip = head.right, _tip(head)
    top = head.height + 4
    x = max(half + 22, down.right + 26 + side.left)
    extra = {"added": "（追加された経路）", "removed": "（削除された経路）"}.get(op, "")
    parts = [head.svg, _line([(half, tip), (x, tip), (x, top)], op), _at(x, top, side.svg),
             _label(half + 4, tip - 6, yes + extra, op), _label(7, head.height + 18, no),
             _line([(0, head.height), (0, top)]), _at(0, top, down.svg)]
    right = max(x + side.right, half + 8 + _width(yes + extra) * .95)
    end = top + max(side.height, down.height)
    if side.alive:
        end += 18
        parts.append(_arrow([(x, top + side.height), (x, end), (0, end)], op))
        if case:
            parts.append(_label(8, end - 6, "次の分岐先へ"))
    elif not other:
        end += 6
    if down.alive:
        parts.append(_line([(0, top + down.height), (0, end)]))
    return Block("".join(parts), max(head.left, down.left), right, end, side.alive or down.alive)


def _loop(n: dict, head: Block, kids: list, in_try: bool) -> Block:
    op = n["op"]
    body = _sequence(kids, None, in_try, "loop", op)
    half, tip, top = head.right, _tip(head), head.height + 4
    x = max(half + 22, 26 + body.left)
    end, back = top + body.height + 16, x + max(body.right, 0) + 16
    parts = [head.svg, _line([(half, tip), (x, tip), (x, top)], op), _at(x, top, body.svg),
             _label(half + 4, tip - 6, "繰り返す間"), _label(7, head.height + 18, "終わったら")]
    if body.alive:
        parts.append(_arrow([(x, top + body.height), (x, end), (back, end), (back, -15), (0, -15)], op))
    parts.append(_line([(0, head.height), (0, end + 6)]))
    return Block("".join(parts), head.left, back + 4, end + 6)


def _try(n: dict, kids: list, rest, in_try) -> Block:
    op = n["op"]
    body = _frame(_sequence([c for c in kids if c["slot"] != "catch"], rest, in_try, "try", op), "例外を監視する処理", op)
    catch = [c for c in kids if c["slot"] == "catch"]
    if not catch:
        return body
    parts, right, end, alive = [body.svg], body.right, body.height, body.alive
    for c in catch:
        block = _sequence([c], rest, in_try, "", op)
        x = right + 30 + block.left
        parts += [_line([(right if c is catch[0] else body.right, 14), (x, 14), (x, 20)], "aside"), _at(x, 20, block.svg)]
        if c is catch[0]:
            parts.append(_label(body.right + 5, 9, "例外が起きたとき"))
        bottom = 20 + block.height
        if block.alive:
            level = max(body.height, bottom) + 16
            parts.append(_arrow([(x, bottom), (x, level), (0, level)], op))
            end = max(end, level)
        end, right, alive = max(end, bottom), max(x + block.right, body.right + 120), alive or block.alive
    if body.alive:
        parts.append(_line([(0, body.height), (0, end)]))
    return Block("".join(parts), body.left, right, end, alive)


# ---- 件数と終わり方 ------------------------------------------------------

def _size(n: dict) -> int:
    """変更後の版にある文の数。"""
    if n["op"] == "fold":
        return n["count"]
    return (n["op"] != "removed") + sum(map(_size, n.get("children") or []))


def _text(n: dict) -> str:
    return (n["after"] or n["before"])["text"]


def _leaves(n: dict) -> bool:
    """この文の次へは進まないと言えるか。"""
    return n["op"] != "fold" and n["kind"] == "exit" and leaves(_text(n))


def _may_fall(case: dict, op: str) -> bool:
    """次の分岐先へ処理が続く可能性があるか。新旧のどちらかで終了の文で終わらなければ、ある。"""
    kids = case.get("children") or []
    for other in ("removed", "added"):  # other を除くと、片方の版の並びになる
        if op == other:  # switch 自体がない版は見ない
            continue
        side = [k for k in kids if k["op"] != other]
        if not side or not _leaves(side[-1]):
            return True
    return False


def _uncountable(nodes: list, i: int) -> bool:
    """i 番目の文の後に続く処理の件数を、正確に言えないか。"""
    n = nodes[i]
    if n["op"] == "fold":
        return False
    # 削除された終了の先でも、残りの途中で終了するなら、全部へ進むとは言えない
    stops = n["op"] == "removed" and any(c["op"] != "removed" and stays(c) for c in nodes[i + 1:])
    return stops or _moved_later(nodes[:i], n)


def _moved_later(entries: list, n: dict) -> bool:
    """前に並ぶ削除された囲みの中に、変更後は n より後（か同じ行）になる文があるか。"""
    stack = [c for e in entries if e["op"] == "removed" for c in e.get("children") or []]
    while stack:
        c = stack.pop()
        if c.get("moved") and (not n.get("after") or c["after"]["line"] >= n["after"]["line"]):
            return True
        stack.extend(c.get("children") or [] if c.get("op") == "removed" else [])
    return False


def _ending(n: dict, rest: int | None, in_try: bool) -> str:
    text = _text(n)
    if not leaves(text):  # マクロなどは条件付きかもしれない
        return ("変更前は" if n["op"] == "removed" and "only" not in n else "") + "ここで終了することがある"
    if text.startswith("break"):
        return "この繰り返し・分岐を抜ける"
    if text.startswith("continue"):
        return "次の繰り返しへ"
    before = "変更前は" if n["op"] == "removed" and "only" not in n else ""
    if text.startswith("goto"):
        return f"{before}指定の場所へ移る"
    throws = text.startswith(("throw", "raise"))
    if throws and in_try:
        return f"{before}例外を投げる"
    if n["op"] == "added" and rest:
        return f"ここで終了（この後の{rest}件を通らない）"
    if before and rest:
        return f"変更前はここで終了（変更後はこの後の{rest}件へ進む）"
    return f"{before}ここで終了"


# ---- 図形 --------------------------------------------------------------

def _content(n: dict, width: float) -> list[list[tuple[str, str]]]:
    """行ごとの (文字列, 種別) の並び。変更は、変更前と変更後を上下に並べる。"""
    if n["op"] == "changed" and n.get("only"):
        return _wrap([(n[n["only"]]["text"], "")], width)
    if n["op"] != "changed":
        return _wrap([(_text(n), "")], width)
    before, after = n["before"]["text"], n["after"]["text"]
    a, b = (re.findall(r"\w+|\s+|.", t, re.S) for t in (before, after))
    old, new = [], []
    for op, i, j, k, m in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        old.append(("".join(a[i:j]), "old" + ("" if op == "equal" else " hit")))
        new.append(("".join(b[k:m]), "new" + ("" if op == "equal" else " hit")))
    lines = _wrap(old, width) + _wrap(new, width)
    if truncated_same(before, after):
        lines += _wrap([(TRUNCATED_NOTE, "")], width)
    return lines


def _wrap(runs: list[tuple[str, str]], width: float) -> list[list[tuple[str, str]]]:
    lines, used = [[]], 0.0
    for text, css in runs:
        for token in re.findall(r"\w+|\s+|->|::|&&|\|\||<<|>>|[<>=!+*/-]=|\"(?=\w)\w+|.", text, re.S):
            if used and used + _width(token) > width:
                lines.append([])
                used = 0.0
                if token.isspace():
                    continue
            while _width(token) > width:
                cut = max(1, int(width / CHAR) if token.isascii() else int(width / CHAR / 2))
                lines[-1].append((token[:cut], css))
                lines.append([])
                token = token[cut:]
            lines[-1].append((token, css))
            used += _width(token)
    return [line for line in lines if line] or [[("", "")]]


def _width(text: str) -> float:
    return sum(CHAR * (2 if unicodedata.east_asian_width(c) in "WFA" else 1) for c in text)


def _lines_svg(lines: list, y: float, x: float, anchor: str) -> str:
    out = []
    for i, line in enumerate(lines):
        spans = "".join(f'<tspan class="{css}">{escape(t)}</tspan>' if css else escape(t) for t, css in _join(line))
        out.append(f'<text class="code" x="{x:g}" y="{y + i * LINE:g}" text-anchor="{anchor}" xml:space="preserve">{spans}</text>')
    return "".join(out)


def _join(line: list) -> list:
    out = []
    for text, css in line:
        if out and out[-1][1] == css:
            out[-1] = (out[-1][0] + text, css)
        else:
            out.append((text, css))
    return out


def _tag(n: dict) -> str:
    return "既存の処理" if n.get("moved") else escape(guard_note(n)) or OP.get(n["op"], "")


def _where(n: dict) -> str:
    side = n.get("only") or ("after" if n["after"] else "before")
    return f'{"旧" if side == "before" else ""}{(n[side] or n["after"] or n["before"])["line"]}行'


def _shape(n: dict, form: str) -> Block:
    """四角（処理）、六角（繰り返し・分岐先）、角丸（終了）。"""
    half, inset = BOX / 2, 14 if form == "box" else 24
    lines = _content(n, BOX - 2 * inset)
    height = HEAD + len(lines) * LINE + 14
    if form == "hexagon":
        mid = height / 2
        outline = f'<path d="M{-half + 14:g} 0H{half - 14:g}L{half:g} {mid:g}L{half - 14:g} {height}H{-half + 14:g}L{-half:g} {mid:g}Z"/>'
    else:
        outline = f'<rect x="{-half:g}" y="0" width="{BOX}" height="{height}" rx="{4 if form == "box" else 18}"/>'
    tag = _tag(n) or {"loop": "繰り返し", "case": "分岐先"}.get(n["kind"], "")
    svg = (f'<g class="n {_css(n)}">{outline}<text class="tag" x="{-half + inset:g}" y="17">{tag}</text>'
           f'<text class="where" x="{half - inset:g}" y="17" text-anchor="end">{_where(n)}</text>'
           f'{_lines_svg(lines, HEAD + 17, -half + inset, "start")}</g>')
    return Block(svg, half, half, height)


def _diamond(n: dict) -> Block:
    lines = _content(n, 142)
    if len(lines) > 5:  # 長い条件は、ひし形だと大きくなりすぎる
        return _shape(n, "hexagon")
    head = "・".join(filter(None, (_tag(n), _where(n))))
    wide = max([_width(head) * .85] + [sum(_width(t) for t, _ in line) for line in lines])
    tall = 15 + len(lines) * LINE
    height = max(72, round(tall / (1 - (wide + 12) / DIAMOND)))
    half, mid = DIAMOND / 2, height / 2
    y = mid - tall / 2 + 11
    svg = (f'<g class="n {_css(n)}"><path d="M0 0L{half:g} {mid:g}L0 {height}L{-half:g} {mid:g}Z"/>'
           f'<text class="tag" x="0" y="{y:g}" text-anchor="middle">{head}</text>'
           f'{_lines_svg(lines, y + LINE, 0, "middle")}</g>')
    return Block(svg, half, half, height)


def _exit(n: dict, rest, in_try) -> Block:
    shape = _shape(n, "pill")
    note = _ending(n, rest, in_try)
    lines = _wrap([(note, "")], BOX + 10) if _width(note) * .85 > BOX else [[(note, "")]]
    text = "".join(f'<text class="ending" x="0" y="{shape.height + 18 + i * 16}" text-anchor="middle">'
                   f'{"■ " if not i else ""}{escape("".join(t for t, _ in line))}</text>' for i, line in enumerate(lines))
    return Block(f'<g data-ending="{escape(note, quote=True)}">{shape.svg}{text}</g>', shape.left, shape.right,
                 shape.height + 8 + 16 * len(lines) + 4, not _leaves(n))


def _frame(body: Block, title: str, op: str) -> Block:
    left = max(body.left, 90) + 12
    right = max(body.right, _width(title) * .9 - left + 24) + 12
    height = 22 + body.height + (18 if body.alive else 8)
    svg = (f'<g class="frame {op}"><rect x="{-left:g}" y="0" width="{left + right:g}" height="{height:g}" rx="6"/></g>'
           f'<text class="note" x="{-left + 10:g}" y="16">{title}</text>{_at(0, 22, body.svg)}')
    if body.alive:
        svg += _line([(0, 22 + body.height), (0, height)], op)
    return Block(svg, left, right, height, body.alive)


def _css(n: dict) -> str:
    return "moved" if n.get("moved") else n["op"]


def _tip(head: Block) -> float:
    match = re.search(r'L[\d.]+ ([\d.]+)L', head.svg)  # ひし形・六角の右の角
    return float(match.group(1)) if match else head.height / 2


def _at(x: float, y: float, svg: str) -> str:
    return f'<g transform="translate({x:g} {y:g})">{svg}</g>' if svg else ""


def _pill(x: float, y: float, text: str, css: str) -> str:
    return (f'<g class="n {css}"><rect x="{x - 60:g}" y="{y:g}" width="120" height="28" rx="14"/>'
            f'<text class="note" x="{x:g}" y="{y + 19:g}" text-anchor="middle">{text}</text></g>')


def _label(x: float, y: float, text: str, op: str = "") -> str:
    return f'<text class="label {op}" x="{x:g}" y="{y:g}">{text}</text>' if text else ""


def _line(points: list, op: str = "same") -> str:
    return f'<path class="edge {op}" d="M{"L".join(f"{x:g} {y:g}" for x, y in points)}"/>'


def _arrow(points: list, op: str = "same") -> str:
    (px, py), (x, y) = points[-2:]
    if px == x:
        head = f"M{x:g} {y:g}l-4.5 -8h9z"
    else:
        way = 1 if px > x else -1
        head = f"M{x:g} {y:g}l{8 * way} -4.5v9z"
    return _line(points, op) + f'<path class="tip {op}" d="{head}"/>'
