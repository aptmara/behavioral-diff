"""flow を「いつ・変更前の動き・変更後の動き」の文にまとめる。

文は決まった型に当てはめて作る。条件は、このPRで変わった代入を名前でたどって言い換える（推定）。
言い換えは、その名前への代入が1つだけのときに限り、元の条件も残す。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .flowchart import TRUNCATED_NOTE, _moved_later, _size, _text, truncated_same

MAX_ITEMS = 6
NAME = re.compile(r"^(?:\w+(?:\.|->|::))*(\w+)$")
CONSTANT = re.compile(r"\w+::\w+(?!\s*[(<:\w])")


@dataclass
class Row:
    function: dict
    when: tuple  # (条件の文, 言い方) を外側から並べたもの
    before: list  # 動きの列。`…` で囲んだ部分がコード
    after: list
    raw: str = ""  # 言い換える前の条件
    node: dict | None = None


@dataclass
class Group:
    when: tuple
    rows: list = field(default_factory=list)
    causes: list = field(default_factory=list)  # きっかけになる呼び出し
    values: list = field(default_factory=list)  # 条件の値を決める代入


def groups(functions: list) -> list[Group]:
    rows = [row for f in functions for row in _function_rows(f)]
    definitions = _definitions(rows)
    used, found = set(), {}
    for row in rows:
        when, path = _resolve(row.when, definitions)
        if when != row.when:
            row.raw = when_text(row.when)
        group = found.setdefault(when, Group(when))
        group.rows.append(row)
        group.values += [d for d in path if d not in group.values]
    for group in found.values():
        if not group.when:
            continue
        texts = " ".join(t for t, _ in group.when)
        names = set(re.findall(r"\w+", texts))
        for name, items in definitions.items():  # 条件に残った名前の値を決める代入
            if name in names:
                group.values += [d for d in items if d not in group.values]
        constants = set(CONSTANT.findall(texts))
        for row in rows:
            n = row.node
            if n and n["kind"] == "call" and n["op"] in ("added", "changed") and row not in group.rows:
                if constants & set(passed(row)):
                    group.causes.append(row)
        known = {_defines(d.node)[0] for d in group.values}
        for row in rows:  # 条件の値を引数として渡すだけの変更
            n = row.node
            if n and n["kind"] == "call" and n["op"] == "changed" and n["before"] and row not in group.causes:
                if _name(n["before"]["text"]) == _name(n["after"]["text"]):
                    old, new = (re.findall(r"\w+", n[s]["text"]) for s in ("before", "after"))
                    gained = set(new) - set(old)
                    if gained and gained <= known and [w for w in new if w not in gained] == old:
                        group.values.append(row)
        used.update(id(r) for r in group.causes + group.values)
    out = []
    for group in found.values():
        group.rows = [r for r in group.rows if id(r) not in used]
        if group.rows:
            out.append(group)
    return sorted(out, key=lambda g: (not g.when, not g.causes))


def passed(row: Row) -> list:
    """きっかけの呼び出しで、新しく渡すようになった定数。"""
    n = row.node
    before = CONSTANT.findall((n["before"] or {}).get("text", ""))
    return list(dict.fromkeys(c for c in CONSTANT.findall(n["after"]["text"]) if c not in before))


def when_text(when: tuple) -> str:
    if not when:
        return "条件によらず"
    parts = []
    for text, form in when:
        parts.append(form.replace("%", f"`{_flat(text)}`"))
    return "、かつ ".join(parts)


# ---- 1つの関数を行にする ---------------------------------------------------

def _function_rows(f: dict) -> list[Row]:
    if f["match"] in ("added", "removed"):
        rows = [r for n in f["flow"] if n["op"] != "fold" and _defines(n) for r in [Row(f, (), [], [f"`{_text(n)}` にする"], node=n)]]
        rest = [n for n in f["flow"] if n["op"] == "fold" or not _defines(n)]
        whole = "関数を追加" if f["match"] == "added" else "関数がない（削除）"
        items = _actions(rest, "after" if f["match"] == "added" else "before")
        row = Row(f, (), ["関数がない"], [whole, *items]) if f["match"] == "added" else Row(f, (), items or ["関数がある"], [whole])
        return rows + [row] if items or not rows or f["match"] == "removed" else rows
    rows = _walk(f, f["flow"], (), 0)
    if not rows:
        text = "引数や戻り値の型" if f["match"] == "signature_changed" else "関数の内容"
        rows = _from_changes(f) or [Row(f, (), [f"{text}が前の形"], [f"{text}を変更"])]
    return rows


def _from_changes(f: dict) -> list[Row]:
    """流れを出せないアダプタ用。"""
    rows = []
    for c in f["changes"]:
        when = tuple((t, "% のとき") for t in c.get("context") or [])
        rows.append(Row(f, when, *([f"`{c[s]['text']}`"] if c[s] else ["何もしない"] for s in ("before", "after"))))
    return rows


def _walk(f: dict, nodes: list, when: tuple, rest: int | None) -> list[Row]:
    rows = []
    nodes = _pair_wrapped(nodes)
    for i, n in enumerate(nodes):
        op = n["op"]
        if op == "fold" or n.get("skip"):
            continue
        after = None if rest is None or _moved_later(nodes[:i], n) else rest + sum(map(_size, nodes[i + 1:]))
        kids = n.get("children") or []
        lambdas = [k for k in kids if k.get("slot") == "lambda"]
        kids = [k for k in kids if k.get("slot") != "lambda"]
        if op in ("added", "removed"):
            rows += _one_sided(f, n, kids, when, after)
            if lambdas:
                rows += _walk(f, lambdas, when + (("", "後で呼ばれる処理の中で"),), None)
            continue
        if op == "changed":
            rows.append(_changed(f, n, when))
        rows += _walk(f, lambdas, when, None) if lambdas else []
        if n["kind"] == "condition":
            rows += _walk(f, [k for k in kids if k.get("slot") != "else"], when + ((_text(n), "% のとき"),), after)
            rows += _walk(f, [k for k in kids if k.get("slot") == "else"], when + ((_text(n), "% でないとき"),), after)
        elif n["kind"] == "case":
            rows += _walk(f, kids, when + ((_text(n), "% に当てはまるとき"),), None)
        elif n["kind"] in ("loop", "switch", "try"):
            rows += _walk(f, kids, when, None)
        else:
            catch = (("", "例外が起きたとき"),) if n.get("slot") == "catch" else ()
            rows += _walk(f, kids, when + catch, None if catch else after)
    return rows


def _pair_wrapped(nodes: list) -> list:
    """同じ文が囲みの内外へ移っただけ（順序も変わった）なら、追加と削除を1つの移動とみなす。"""
    nodes = [dict(n) for n in nodes]
    for outer in nodes:
        if outer["op"] not in ("added", "removed") or outer.get("kind") != "condition":
            continue
        other = "removed" if outer["op"] == "added" else "added"
        kids = []
        for kid in outer.get("children") or []:
            match = next((n for n in nodes if n["op"] == other and not n.get("skip") and not n.get("children")
                          and kid["op"] == outer["op"] and not kid.get("children")
                          and n["kind"] == kid["kind"] and _text(n) == _text(kid)), None)
            if match:
                match["skip"] = True
                kid = {**kid, "op": "same", "moved": True, "reordered": True,
                       "before": kid["before"] or match["before"], "after": kid["after"] or match["after"]}
            kids.append(kid)
        outer["children"] = kids
    return nodes


def _one_sided(f: dict, n: dict, kids: list, when: tuple, rest: int | None) -> list[Row]:
    added = n["op"] == "added"

    def row(at, old, new):
        return Row(f, at, *((old, new) if added else (new, old)), node=n)

    if n["kind"] != "condition":
        rows = [row(when, ["何もしない"], _actions([{**n, "children": kids}], "after" if added else "before", rest))]
        moved = _moved(kids)
        return rows + ([row(when, _names(moved), [f"`{_text(n)}` の中で実行"])] if moved else [])
    rows = []
    for slot, yes, no in (("then", "% のとき", "% でないとき"), ("else", "% でないとき", "% のとき")):
        side = [k for k in kids if (k.get("slot") == "else") == (slot == "else")]
        kept, new = _moved(side), [k for k in side if not k.get("moved")]
        if kept:  # 前からあった処理に条件が付いた（外れた）
            note = "（順番も変わる）" if any(k.get("reordered") for k in kept) else ""
            rows.append(row(when + ((_text(n), no),), [*_names(kept), *([note] if note else [])], ["実行しない"]))
        if new:
            last = new[-1]
            stops = last["op"] != "fold" and last["kind"] == "exit" and _text(last).startswith(("return", "co_return"))
            before = [f"この後の{rest}件の処理へ進む"] if stops and rest else ["何もしない"]
            rows.append(row(when + ((_text(n), yes),), before, _actions(new, "after" if added else "before", rest if added else None)))
    if not kids:
        rows.append(row(when, ["この条件はない"], [f"`{_text(n)}` を調べる"]))
    return rows


def _changed(f: dict, n: dict, when: tuple) -> Row:
    old, new = n["before"]["text"], n["after"]["text"]
    if truncated_same(old, new):
        return Row(f, when, [f"`{_flat(old)}`"], [f"`{_flat(new)}`", TRUNCATED_NOTE], node=n)
    if n["kind"] == "condition":
        does = _actions([k for k in n.get("children") or [] if k.get("slot") not in ("else", "lambda")], "after")
        target = "、".join(does[:3]) if does else "中の処理へ進む"
        return Row(f, when, [f"`{old}` のとき、{target}"], [f"`{new}` のとき、{target}"], node=n)
    left, right = _split(old), _split(new)
    if n["kind"] in ("assign", "declare") and left and right and left[0] == right[0]:
        if left[2] in ("true", "false") and re.search(r"[=!<>]=|&&|\|\||[<>!]", right[2]):
            return Row(f, when, [f"`{left[1]}` はいつも `{left[2]}`"], [f"`{right[1]}` は `{right[2]}` のときだけ `true`"], node=n)
        return Row(f, when, [f"`{left[1]}` は `{left[2]}`"], [f"`{right[1]}` は `{right[2]}`"], node=n)
    return Row(f, when, [f"`{old}`"], [f"`{new}`"], node=n)


def _moved(nodes: list) -> list:
    return [n for n in nodes if n.get("moved")]


def _names(nodes: list) -> list:
    return _limit([_does(n) for n in nodes])


def _actions(nodes: list, side: str, rest: int | None = None, lead: str = "") -> list:
    out = []
    for n in nodes:
        if n["op"] == "fold":
            out.append(f"{lead}変更のない処理 {n['count']}件")
            continue
        text, kids = (n.get(side) or n["after"] or n["before"])["text"], n.get("children") or []
        if n["kind"] == "condition":
            for slot, form in (("then", "のとき"), ("else", "でないとき")):
                inner = [k for k in kids if (k.get("slot") == "else") == (slot == "else") and k.get("slot") != "lambda"]
                out += _actions(inner, side, None, f"{lead}`{_flat(text)}` {form} ") if inner else []
        elif n["kind"] == "exit":
            if text.startswith(("return", "co_return")):
                skip = f"（この後の{rest}件は実行しない）" if rest and side == "after" else ""
                value = f"`{_flat(text)}` で" if text.strip(" ;") != "return" else ""
                out.append(f"{lead}{value}関数を終える{skip}")
            else:
                out.append(f"{lead}`{_flat(text)}`")
        elif n["kind"] in ("assign", "declare"):
            parts = _split(text)
            long = parts and len(text) > 70
            out.append(f"{lead}`{parts[1]}` を設定" if long else f"{lead}`{_flat(text)}`")
        else:
            out.append(f"{lead}{_short(n)} を実行" if n["kind"] == "call" else f"{lead}`{_flat(text)}`")
            out += _actions([k for k in kids if k.get("slot") != "lambda"], side, None, lead)
    return _limit(out)


def _limit(items: list) -> list:
    return items if len(items) <= MAX_ITEMS else items[:MAX_ITEMS - 1] + [f"ほか{len(items) - MAX_ITEMS + 1}件"]


def _does(n: dict) -> str:
    if n["kind"] in ("assign", "declare") and _split(_text(n)):
        return f"`{_split(_text(n))[1]}` を設定"
    return f"{_short(n)} を実行"


def _short(n: dict) -> str:
    """呼び出しは引数を省いて名前だけにする。全文は処理の流れの図にある。"""
    text = _text(n)
    match = re.match(r"^((?:\w+(?:\.|->|::))*\w+)\(", text)
    return f"`{match.group(1) if match else _flat(text)}`"


def _name(text: str) -> str:
    return text.partition("(")[0]


def _flat(text: str) -> str:
    text = " ".join(text.split()).replace("`", "'")
    return text if len(text) <= 160 else text[:159] + "…"


# ---- 条件の言い換え -------------------------------------------------------

def _split(text: str):
    """「型 対象 = 値」か「対象(値)」を (名前, 対象, 値) に分ける。"""
    head, sep, value = text.partition(" = ")
    if sep:
        target = head.split()[-1].lstrip("*&") if head.split() else ""
    else:
        match = re.match(r"^(\w+)\((.*)\)$", text, re.S)
        if not match:
            return None
        target, value = match.groups()
    name = NAME.match(target)
    return (name.group(1), target, value.strip()) if name and value.strip() else None


def _defines(n: dict):
    if n["op"] not in ("added", "changed") or n["kind"] not in ("assign", "declare"):
        return None
    return _split(n["after"]["text"])


def _definitions(rows: list) -> dict:
    out: dict = {}
    for row in rows:
        parts = _defines(row.node) if row.node else None
        if parts:
            out.setdefault(parts[0], []).append(row)
    return out


def _resolve(when: tuple, definitions: dict) -> tuple[tuple, list]:
    out, path = [], []
    for text, form in when:
        seen = set()
        while form in ("% のとき", "% でないとき"):
            plain = text.strip()
            if plain.startswith("!") and NAME.match(plain[1:]):
                text, form = plain[1:], "% でないとき" if form == "% のとき" else "% のとき"
                continue
            name = NAME.match(plain)
            items = definitions.get(name.group(1), []) if name else []
            if len(items) != 1 or name.group(1) in seen or items[0].when or items[0].node["op"] == "changed":
                break
            seen.add(name.group(1))
            path.append(items[0])
            text = _split(items[0].node["after"]["text"])[2]
        out.append((text, form))
    return tuple(out), path
