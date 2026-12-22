"""report.json の辞書から、外部通信なしで開ける index.html を作る。

中身はすべて静的なHTMLとして出力し、スクリプトは関数の切り替えだけに使う。
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher
from html import escape
from pathlib import Path

from .summary_md import TRUNCATED_NOTE, truncated_same

KIND = {"condition": "条件", "loop": "繰り返し", "switch": "分岐", "case": "分岐先", "assign": "代入",
        "call": "呼び出し", "declare": "宣言", "exit": "終了", "try": "例外処理", "other": "文"}
OP = {"added": "追加", "removed": "削除", "changed": "変更"}
MATCH = {"added": ("new", "新規関数"), "removed": ("gone", "削除した関数"), "ambiguous": ("mod", "対応が曖昧")}
WARNING = {"unit_failed": "解析できず", "before_failed": "変更前を解析できず", "unsupported_language": "未対応言語",
           "config_changed": "構成の変更", "outside_changed": "関数外・無効部分の変更", "unresolved_file": "対象を特定できず",
           "outside_unknown": "関数外を比較できず", "input_unchecked": "未確認の入力",
           "unit_one_sided": "片方の版にだけある解析単位", "unclassified_changed": "分類できない変更"}
PATH_KINDS = {"condition", "loop", "switch", "case", "exit", "try"}


def e(value) -> str:
    return escape("" if value is None else str(value), quote=True)


def code(text) -> str:
    return f"<code>{e(text)}</code>"


def write_html(report: dict, path: Path) -> None:
    Path(path).write_text(render(report), encoding="utf-8", newline="\n")


# ---------------------------------------------------------------- 全体

def render(r: dict) -> str:
    title = r.get("title") or "変更の確認"
    cmp_ = r["comparison"]
    functions = _with_labels(r["functions"])
    r = {**r, "functions": functions}
    body = [
        '<header class="top"><div class="wrap">',
        f"<h1>{e(title)}</h1>",
        f'<p class="shas">{_revision(cmp_, "before")}<span aria-hidden="true">→</span>{_revision(cmp_, "after")}</p>',
        _summary(r), "</div></header>",
        '<main class="wrap">', _warnings(r["warnings"]),
        '<section aria-labelledby="h-diff"><h2 id="h-diff">動作差分</h2>',
        '<p class="note">コードを読み取って見つけた差です。実行して確かめた結果ではありません。</p>',
        _table(functions, r["summary"].get("unclassified", 0)), "</section>",
        '<section aria-labelledby="h-map"><h2 id="h-map">コード構造の変化</h2>', _map(r),
        '<div class="detail">', _nav(functions), '<div class="panels">',
        *[_panel(f, r) for f in functions], "</div></div></section>", "</main>",
    ]
    return (f'<!doctype html>\n<html lang="ja"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(title)}</title>'
            f"<style>{CSS}</style></head><body>{''.join(body)}<script>{JS}</script></body></html>\n")


def _with_labels(functions: list) -> list:
    """短い名前が重なる関数（多重定義など）には、引数を付けて区別する。"""
    names = [f["short_name"] for f in functions]
    out = []
    for f in functions:
        name = f["short_name"]
        start = f["display"].find("(", max(f["display"].rfind(name), 0) + len(name))
        label = name + f["display"][start:] if names.count(name) > 1 and start >= 0 else name
        out.append({**f, "label": label})
    return out


def _diff_text(before: str, after: str) -> str:
    """新旧の式。変わった部分だけを強調する。"""
    a, b = (re.findall(r"\w+|\s+|.", t, re.S) for t in (before, after))
    old, new = [], []
    for op, i, j, k, m in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        left, right = e("".join(a[i:j])), e("".join(b[k:m]))
        old.append(left if op == "equal" or not left else f"<mark>{left}</mark>")
        new.append(right if op == "equal" or not right else f"<mark>{right}</mark>")
    note = f' <span class="sub">{TRUNCATED_NOTE}</span>' if truncated_same(before, after) else ""
    return f'<del>{"".join(old)}</del> <span aria-hidden="true">→</span> <ins>{"".join(new)}</ins>{note}'


def _revision(cmp_: dict, side: str) -> str:
    sha, label = cmp_.get(side) or "", cmp_.get(side + "_label") or ""
    name = {"before": "変更前", "after": "変更後"}[side]
    return f"<span>{name} {code(sha[:10])} {e(label)}</span>"


def _summary(r: dict) -> str:
    s = r["summary"]
    failed = s.get("units_failed", 0)
    items = [("変更した関数", s["changed"], ""), ("新規関数", s["added"], ""), ("削除した関数", s["removed"], ""),
             ("解析できた単位", f'{s["units_ok"]} / {s["units_total"]}', "warn" if failed else "")]
    if s.get("unclassified"):
        items.insert(3, ("分類できない変更", s["unclassified"], "warn"))
    return '<dl class="summary">' + "".join(
        f'<div class="{c}"><dt>{e(k)}</dt><dd>{e(v)}</dd></div>' for k, v, c in items) + "</dl>"


def _warnings(warnings: list) -> str:
    if not warnings:
        return ""
    rows = "".join(
        f'<li><b>{e(WARNING.get(w["kind"], w["kind"]))}</b> {code(w["path"]) if w.get("path") else ""} '
        f'{e(w.get("message"))}{_warning_detail(w)}</li>' for w in warnings)
    return (f'<details class="warnings"{" open" if len(warnings) <= 6 else ""}>'
            f"<summary>未確認の範囲 {len(warnings)}件</summary><ul>{rows}</ul></details>")


def _warning_detail(w: dict) -> str:
    return f'<div class="sub">{e(w["detail"])}</div>' if w.get("detail") else ""


# ---------------------------------------------------------------- 動作差分の表

def _table(functions: list, unclassified: int = 0) -> str:
    if not functions:
        if unclassified:
            return f'<p class="empty">分類できない変更のある関数が{unclassified}件あります。差の内容は表示できません。</p>'
        return '<p class="empty">解析できた範囲に、関数の変更はありません。</p>'
    rows = []
    for f in functions:
        changes = f["changes"]
        shown = "".join(f"<li>{_change_line(c)}</li>" for c in changes[:5])
        more = f'<li class="sub">ほか{len(changes) - 5}件</li>' if len(changes) > 5 else ""
        if not changes:
            shown = f'<li>{e(_whole_change(f))}</li>'
        rows.append(f'<tr><td><a href="#{e(f["id"])}">{_breakable(f["label"])}</a>{_badge(f)}'
                    f'<div class="sub">{e(_place(f))}</div></td><td><ul class="plain">{shown}{more}</ul></td>'
                    f"<td>{_evidence(f)}</td></tr>")
    return ('<div class="scroll"><table class="diffs"><thead><tr><th>関数</th><th>変更前 → 変更後</th><th>確認の状態</th></tr></thead>'
            f"<tbody>{''.join(rows)}</tbody></table></div>")


def _whole_change(f: dict) -> str:
    return {"added": "関数を追加", "removed": "関数を削除", "signature_changed": "引数や戻り値の型を変更"}.get(
        f["match"], "関数を変更")


def _change_line(c: dict) -> str:
    kind, _, op = c["kind"].rpartition("_")
    label = f'<span class="tag {op}">{KIND.get(kind, "文")}を{OP.get(op, op)}</span> '
    if op == "changed":
        return label + _diff_text(c["before"]["text"], c["after"]["text"])
    side = c["after"] if op == "added" else c["before"]
    n = c.get("descendants") or 0
    notes = [f"{OP[op]}された処理 {n}件"] if n else []
    if c.get("moved"):
        notes.append(f'既存の処理 {c["moved"]}件{"を囲む" if op == "added" else "の囲みを外す"}')
    inner = f' <span class="sub">{"、".join(notes)}</span>' if notes else ""
    return f'{label}<code>{e(side["text"])}</code>{inner}'


def _evidence(f: dict) -> str:
    state = {"executed_diff": "実行差あり", "executed_match": "観測範囲で一致", "unstable": "不安定",
             "static_only": "静的差分のみ", "unverified": "未確認"}.get(f["status"], f["status"])
    extra = "未実行" if f["status"] == "static_only" else ""
    return f'{e(state)}<div class="sub">{extra}</div>'


def _place(f: dict) -> str:
    side = f["after"] or f["before"]
    return f'{side["path"]}:{side["start"]}'


def _badge(f: dict) -> str:
    return f' <span class="badge">{MATCH[f["match"]][1]}</span>' if f["match"] in MATCH else ""


def _breakable(name: str) -> str:
    return e(name).replace("::", "::<wbr>")


def _changes_path(f: dict) -> bool:
    return any(c["kind"].rpartition("_")[0] in PATH_KINDS or _has_path(c) for c in f["changes"])


def _has_path(c: dict) -> bool:
    return bool(c.get("changes_path"))


# ---------------------------------------------------------------- 変更マップ

def _map(r: dict) -> str:
    unknown = {w.get("path") for w in r["warnings"] if w["kind"] == "outside_unknown"}
    by_id = {f["id"]: f for f in r["functions"]}
    total = sum(_lines(f) for f in by_id.values())
    floor = max(4, total * 0.035)
    blocks = []
    for file in r["files"]:
        cells = [(max(floor, _lines(by_id[i])), by_id[i]) for i in file["functions"] if i in by_id]
        weight = sum(w for w, _ in cells) or floor
        blocks.append((weight, file, cells))
    if not blocks:
        return ""
    width, height = 1200.0, 380.0
    out = []
    ordered = sorted(blocks, key=lambda b: -b[0])
    for (weight, file, cells), (x, y, w, h) in zip(ordered, _squarify([b[0] for b in ordered], 0, 0, width, height)):
        inner = []
        cells.sort(key=lambda c: -c[0])
        for (_, f), (cx, cy, cw, ch) in zip(cells, _squarify([c[0] for c in cells], 0, 0, w, max(h - 26, 1))):
            css = MATCH.get(f["match"], ("mod", ""))[0]
            label = {"new": "新規", "gone": "削除"}.get(css, "変更")
            mark = '<span class="mark">条件・経路の変更あり</span>' if _changes_path(f) else ""
            inner.append(
                f'<a class="cell {css}" href="#{e(f["id"])}" data-fn="{e(f["id"])}" title="{e(f["display"])}" '
                f'style="{_box(cx, cy, cw, ch, w, max(h - 26, 1))}"><b>{_breakable(_cell_name(f))}</b>'
                f'<span>{label} {_plusminus(f)}</span>{mark}</a>')
        hidden = len(file.get("unclassified_functions") or [])
        if not cells:
            found = (["分類できない変更"] if hidden else []) + (["関数外・無効部分の変更"] if file.get("outside_changed") else [])
            if file["path"] in unknown:
                found.append("関数外は比較できず")
            reason = "解析できず" if not file["analyzed"] else "・".join(found) or "関数の変更なし"
            inner.append(f'<div class="cell none" style="inset:0"><span>{reason}</span></div>')
        name = file["path"].rpartition("/")[2]
        count = len(file["unchanged_functions"])
        notes = ([f"分類できない変更 {hidden}"] if hidden and cells else []) + ([f"変更なし {count}"] if count else [])
        rest = f'<span class="rest">{"・".join(notes)}</span>' if notes else ""
        out.append(f'<div class="file" style="{_box(x, y, w, h, width, height)}"><div class="fname" title="{e(file["path"])}">'
                   f'<span>{e(name)}</span>{rest}</div><div class="cells">{"".join(inner)}</div></div>')
    legend = ('<ul class="legend"><li>面積：変更行数（少ないものは最小サイズ）</li><li><i class="mod"></i>変更した関数</li>'
              '<li><i class="new"></i>新規関数</li><li><i class="gone"></i>削除した関数</li><li><i class="none"></i>変更なし・関数外など</li></ul>')
    return f'<h3>変更マップ</h3>{legend}<div class="mapbox"><div class="map">{"".join(out)}</div></div>'


def _cell_name(f: dict) -> str:
    head, paren, rest = f["label"].partition("(")
    return head.rpartition("::")[2] + paren + rest


def _lines(f: dict) -> int:
    n = f["structure"]["lines"]
    return (n["added"] or 0) + (n["removed"] or 0)


def _plusminus(f: dict) -> str:
    n = f["structure"]["lines"]
    return f'+{n["added"] or 0} / −{n["removed"] or 0}行'


def _box(x, y, w, h, W, H) -> str:
    return (f"left:{x / W * 100:.3f}%;top:{y / H * 100:.3f}%;width:{w / W * 100:.3f}%;height:{h / H * 100:.3f}%")


def _squarify(values: list, x: float, y: float, w: float, h: float) -> list:
    """面積が値に比例し、なるべく正方形に近い長方形の並びを返す（値は降順）。"""
    if not values:
        return []
    scale = w * h / sum(values)
    areas = [v * scale for v in values]
    result, i = [], 0
    while i < len(areas):
        side = max(min(w, h), 1e-6)
        row, worst = [], float("inf")
        for a in areas[i:]:
            total = sum(row) + a
            ratio = max(max(side * side * v / total ** 2, total ** 2 / (side * side * v)) for v in row + [a])
            if ratio > worst:
                break
            row.append(a)
            worst = ratio
        thick = sum(row) / side
        offset = 0.0
        for a in row:
            length = a / thick
            result.append((x, y + offset, thick, length) if w >= h else (x + offset, y, length, thick))
            offset += length
        if w >= h:
            x, w = x + thick, w - thick
        else:
            y, h = y + thick, h - thick
        i += len(row)
    return result


# ---------------------------------------------------------------- 関数の詳細

def _nav(functions: list) -> str:
    items = "".join(f'<li><a href="#{e(f["id"])}" data-fn="{e(f["id"])}"><span>{_breakable(f["label"])}</span>'
                    f'<small>{_plusminus(f)}</small></a></li>' for f in functions)
    return f'<nav aria-label="変更した関数"><h3>関数の詳細</h3><ol>{items}</ol></nav>'


def _panel(f: dict, r: dict) -> str:
    adapter = next((a for a in r["adapters"] if a["name"] == f["adapter"]), {})
    caps, labels = adapter.get("capabilities", []), adapter.get("labels", {})
    state = labels.get("state", "状態")
    s = f["structure"]
    chips = [f"変更 {_plusminus(f)}"]
    b = s["branches"]
    if "statements" in caps:
        if b["before"] is None or b["after"] is None:
            chips.append(f'分岐数 {b["after"] if b["before"] is None else b["before"]}')
        elif b["before"] != b["after"]:
            chips.append(f'分岐数 {b["before"]} → {b["after"]}')
        else:
            chips.append(f'分岐数 {b["after"]}（変化なし）')
    if "state_accesses" in caps and f["before"] and f["after"]:
        new = sum("write" in a["after"] and "write" not in a["before"] for a in s["state_accesses"])
        old = sum("write" in a["before"] and "write" not in a["after"] for a in s["state_accesses"])
        chips += [f"書き込む{state} +{new}"] if new else []
        chips += [f"書き込む{state} −{old}"] if old else []
    signature = ""
    if f.get("before_display") and f.get("after_display") and f["before_display"] != f["after_display"]:
        signature = f'<p class="sig"><del>{e(f["before_display"])}</del><br><ins>{e(f["after_display"])}</ins></p>'
    elif f["match"] == "signature_changed":
        signature = '<p class="sig">引数や戻り値の型が変わっています。</p>'
    flow = (_sequence(f["flow"]) if f["flow"] else '<p class="empty">処理の中身に差はありません。</p>') \
        if "paths" in caps else '<p class="empty">処理の流れは現在は未対応です。</p>'
    return (f'<article class="panel" id="{e(f["id"])}" tabindex="-1"><h3>{_breakable(f["label"])}{_badge(f)}</h3>'
            f'<p class="sub">{e(f["display"])}<br>{_ranges(f)}</p>{signature}'
            f'<ul class="chips">{"".join(f"<li>{e(c)}</li>" for c in chips)}</ul>'
            f'{_candidates(f, caps)}'
            f'<h4>処理の流れ</h4><ul class="legend flowkey"><li><i class="added"></i>追加</li><li><i class="removed"></i>削除</li>'
            f'<li><i class="changed"></i>変更</li><li><i class="same"></i>既存の処理（変更なし）</li></ul>'
            f'<div class="scroll"><div class="flow"><div class="cap">関数の始まり</div>{flow}</div></div>'
            f"{_accesses(f, caps, labels)}</article>")


def _ranges(f: dict) -> str:
    parts = []
    for side, name in (("before", "変更前"), ("after", "変更後")):
        if f[side]:
            parts.append(f'{name} {e(f[side]["path"])}:{f[side]["start"]}–{f[side]["end"]}')
    return "<br>".join(parts)


def _candidates(f: dict, caps: list) -> str:
    if "typed_comparisons" not in caps:
        return '<p class="sub">確かめるとよい入力は現在は未対応です。</p>'
    rows = []
    for c in f["changes"]:
        for name, values in (c.get("candidates") or {}).items():
            rows.append(f"<li>{code(name)} = {'、'.join(e({'true': 'true', 'false': 'false'}.get(v, v)) for v in values)}</li>")
    rows = list(dict.fromkeys(rows))
    if not rows:
        return ""
    return f'<h4>確かめるとよい入力 <small>候補です。まだ実行していません</small></h4><ul class="cands">{"".join(rows)}</ul>'


def _size(n: dict) -> int:
    """変更後の版にある文の数。"""
    if n["op"] == "fold":
        return n["count"]
    return (n["op"] != "removed") + sum(map(_size, n.get("children") or []))


def _leaves(n: dict) -> bool:
    """この文の次へは進まないと言えるか。"""
    if n["op"] == "fold" or n["kind"] != "exit":
        return False
    return (n["after"] or n["before"])["text"].startswith(
        ("break", "continue", "return", "throw", "co_return", "raise", "goto"))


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


def _moved_later(entries: list, n: dict) -> bool:
    """前に並ぶ削除された囲みの中に、変更後は n より後（か同じ行）になる文があるか。"""
    stack = [c for e in entries if e["op"] == "removed" for c in e.get("children") or []]
    while stack:
        c = stack.pop()
        if c.get("moved") and (not n.get("after") or c["after"]["line"] >= n["after"]["line"]):
            return True
        stack.extend(c.get("children") or [] if c.get("op") == "removed" else [])
    return False


def _sequence(nodes: list, rest: int | None = 0, in_try: bool = False, parent: str = "", op: str = "same") -> str:
    """rest は、この並びの後に続く（変更後の）処理の件数。正確に数えられないときは None。

    parent と op は、この並びを持つ文の種類と扱い。
    """
    out = []
    for i, n in enumerate(nodes):
        following = nodes[i + 1:]
        inside_try = in_try
        if parent == "switch":  # 並んでいる分岐先は数えない。次へ続く分岐先の中では件数を出さない
            after = None if following and _may_fall(n, op) else rest
        else:
            if parent == "try" and n["slot"] != "catch":
                inside_try = True
                following = [m for m in following if m["slot"] != "catch"]
            elif parent == "try":
                following = []
            unsure = rest is None or (n["op"] != "fold" and _moved_later(nodes[:i], n))
            after = None if unsure else rest + sum(map(_size, following))
        out.append(f'<li class="{_li_class(n)}">{_node(n, after, inside_try)}</li>')
    return '<ol class="seq">' + "".join(out) + "</ol>"


def _li_class(n: dict) -> str:
    return "ends" if n["op"] != "fold" and n["kind"] == "exit" else ""


def _node(n: dict, rest: int | None, in_try: bool) -> str:
    if n["op"] == "fold":
        return f'<div class="node fold">変更なし（{n["count"]}件省略）</div>'
    op, kind = n["op"], n["kind"]
    tag = f'<span class="tag {op}">{OP[op]}</span>' if op in OP else ""
    if n.get("moved"):
        tag = '<span class="tag moved">既存の処理</span>'
    if op == "changed":
        text = f'<span class="pair">{_diff_text(n["before"]["text"], n["after"]["text"])}</span>'
    else:
        text = f'<code>{e((n["after"] or n["before"])["text"])}</code>'
    line = n["after"] or n["before"]
    where = f'<span class="line">{"旧" if not n["after"] else ""}{line["line"]}行</span>'
    head = f'<div class="node {op} k-{kind}"><span class="kind">{KIND.get(kind, "文")}</span>{tag}{text}{where}</div>'
    kids = [c for c in n.get("children") or [] if c.get("slot") != "lambda"]
    lambdas = [c for c in n.get("children") or [] if c.get("slot") == "lambda"]
    if lambdas:  # 呼ばれる時期が分からないので、件数は数えない
        head += (f'<div class="inside {op}"><div class="blabel">後で呼ばれる処理（ラムダ）</div>'
                 f'{_sequence(lambdas, None, True)}</div>')
    if not kids:
        return head
    if kind == "condition":
        then = [c for c in kids if c.get("slot") != "else"]
        other = [c for c in kids if c.get("slot") == "else"]
        return (f'{head}<div class="branches {op}">{_branch("はい", then, op, rest, in_try)}'
                f'{_branch("いいえ", other, op, rest, in_try)}</div>')
    label = {"loop": "繰り返す処理", "switch": "分岐先", "case": "この場合の処理", "try": "例外を監視する処理"}.get(kind, "中の処理")
    if kind == "loop":  # 途中で終了すると残りの回も通らないので、件数は数えない
        rest = None
    return (f'{head}<div class="inside {op}"><div class="blabel">{label}</div>'
            f'{_sequence(kids, rest, in_try, kind, op)}</div>')


def _branch(label: str, nodes: list, op: str, rest: int | None, in_try: bool) -> str:
    if nodes:
        ends = nodes[-1]["op"] != "fold" and nodes[-1]["kind"] == "exit"
        content = _sequence(nodes, rest, in_try)
        tail = f'<div class="tail end">{_ending(nodes[-1], rest, in_try)}</div>' if ends else '<div class="tail">次へ</div>'
    else:
        content, tail = "", '<div class="tail">そのまま次へ</div>'
    extra = {"added": "・追加された経路", "removed": "・削除された経路"}.get(op, "") if nodes else ""
    return f'<div class="branch"><div class="blabel">{label}{extra}</div>{content}{tail}</div>'


def _ending(n: dict, rest: int | None, in_try: bool) -> str:
    text = (n["after"] or n["before"])["text"]
    if text.startswith("break"):
        return "この繰り返し・分岐を抜ける"
    if text.startswith("continue"):
        return "次の繰り返しへ"
    before = "変更前は" if n["op"] == "removed" else ""
    if text.startswith("goto"):
        return f"{before}指定の場所へ移る"
    throws = text.startswith(("throw", "raise"))
    if not throws and not text.startswith(("return", "co_return")):
        return f"{before}ここで終了"  # マクロなどは条件付きかもしれないので、件数を出さない
    if throws and in_try:
        return f"{before}例外を投げる"
    if n["op"] == "added" and rest:
        return f"ここで終了（この後の{rest}件を通らない）"
    if before and rest:
        return f"変更前はここで終了（変更後はこの後の{rest}件へ進む）"
    return f"{before}ここで終了"


def _accesses(f: dict, caps: list, labels: dict) -> str:
    state = labels.get("state", "状態")
    title = f"<h4>{e(state)}の読み書き</h4>"
    if "state_accesses" not in caps:
        return title + '<p class="empty">現在は未対応です。</p>'
    rows = f["structure"]["state_accesses"]
    unresolved = f["structure"]["unresolved_accesses"]

    def cell(a: dict, side: str) -> str:
        if not f[side]:
            return '<td class="sub">関数なし</td>'
        have, other = set(a[side]), set(a["after" if side == "before" else "before"])
        out = []
        for mode, label in (("read", "読む"), ("write", "書く")):
            if mode in have:
                css = "" if mode in other or not (f["before"] and f["after"]) else (" added" if side == "after" else " removed")
                out.append(f'<span class="acc{css}">{"+" if css == " added" else "−" if css == " removed" else ""}{label}</span>')
        return f"<td>{''.join(out) or '<span class=sub>なし</span>'}</td>"

    def table(items: list) -> str:
        return ('<div class="scroll"><table class="access"><thead><tr><th>名前</th><th>変更前</th><th>変更後</th></tr></thead><tbody>'
                + "".join(f'<tr><th scope="row">{_breakable(a["name"])}</th>{cell(a, "before")}{cell(a, "after")}</tr>' for a in items)
                + "</tbody></table></div>")

    moved = [a for a in rows if set(a["before"]) != set(a["after"])]
    same = [a for a in rows if set(a["before"]) == set(a["after"])]
    out = [title]
    out.append(table(moved) if moved else '<p class="empty">読み書きの変化は見つかりませんでした。</p>')
    if same:
        out.append(f"<details><summary>変化のないもの {len(same)}件</summary>{table(same)}</details>")
    if unresolved:
        items = "".join(f'<li>{code(u["text"])} <span class="sub">{u.get("line", "")}行</span></li>' for u in unresolved[:30])
        rest = f'<li class="sub">ほか{len(unresolved) - 30}件</li>' if len(unresolved) > 30 else ""
        out.append(f"<details><summary>未解決 {len(unresolved)}件（書き換えるかどうかを特定できない処理）</summary><ul>{items}{rest}</ul></details>")
    out.append(f'<p class="sub">{e(labels.get("state_note", ""))}</p>')
    return "".join(out)


CSS = """
:root{--bg:#f6f7f8;--card:#fff;--ink:#1d2329;--mute:#59636e;--line:#d5dbe1;--soft:#eceff2;--link:#0b5cad;
--add:#dcf3e2;--addl:#2c8a4b;--addt:#14572b;--del:#fbe3e1;--dell:#c24a40;--delt:#8a231b;--chg:#fdf0cf;--chgl:#b98308;--chgt:#6b4a00;
--new:#dbeafa;--newl:#3a7fc4;--newt:#0f457d;--mono:"Cascadia Code",Consolas,"BIZ UDGothic",monospace}
@media (prefers-color-scheme:dark){:root{--bg:#15191d;--card:#1d2328;--ink:#e6eaee;--mute:#a0abb6;--line:#38424b;--soft:#283038;--link:#7db8f2;
--add:#17382a;--addl:#4aa870;--addt:#a9e3bf;--del:#45211f;--dell:#d8695f;--delt:#f6b9b3;--chg:#3f3212;--chgl:#cf9d2c;--chgt:#f3d58c;
--new:#1a3450;--newl:#5b9ad8;--newt:#b5d6f7}}
*{box-sizing:border-box}html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.65 "Yu Gothic UI","Hiragino Sans","Noto Sans JP",sans-serif}
.wrap{max-width:1280px;margin:0 auto;padding:0 24px}a{color:var(--link)}code,del,ins{font-family:var(--mono);font-size:.875em;overflow-wrap:anywhere}
.top{background:var(--card);border-bottom:1px solid var(--line);padding:24px 0 20px}
h1{font-size:24px;line-height:1.4;margin:0 0 4px;font-weight:650}h2{font-size:20px;margin:36px 0 4px}h3{font-size:16px;margin:20px 0 8px}h4{font-size:14px;margin:24px 0 8px}
h4 small{font-weight:400;color:var(--mute);margin-left:8px}.sub,.note,.shas,.empty{color:var(--mute);font-size:13px}.note{margin:0 0 12px}
.shas{display:flex;flex-wrap:wrap;gap:4px 12px;margin:0 0 16px}
.summary{display:flex;flex-wrap:wrap;gap:8px 36px;margin:0}.summary dt{font-size:13px;color:var(--mute)}.summary dd{margin:0;font-size:22px;font-weight:650;line-height:1.3;font-variant-numeric:tabular-nums}
.summary .warn dd{color:var(--chgt)}
.warnings{margin:20px 0 0;background:var(--chg);border:1px solid var(--chgl);border-radius:6px;padding:10px 16px}.warnings summary{font-weight:650;cursor:pointer}.warnings ul{margin:8px 0 4px;padding-left:20px}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%}th,td{text-align:left;vertical-align:top;padding:10px 12px;border-bottom:1px solid var(--line)}thead th{font-size:13px;color:var(--mute);font-weight:500}
.diffs{background:var(--card);border:1px solid var(--line);min-width:720px}.diffs td:first-child{width:27%}.diffs td:last-child{width:120px}.diffs a{font-weight:600;overflow-wrap:anywhere}
.plain{list-style:none;margin:0;padding:0}.plain li+li{margin-top:6px}
del{color:var(--delt);background:var(--del);text-decoration:none;padding:1px 4px;border-radius:3px}ins{color:var(--addt);background:var(--add);text-decoration:none;padding:1px 4px;border-radius:3px}
mark{background:none;color:inherit;font-weight:700;text-decoration:underline;text-decoration-thickness:2px;text-underline-offset:3px}del mark{text-decoration:line-through;text-decoration-thickness:2px}
.tag,.badge{display:inline-block;font-size:12px;line-height:1.5;padding:0 6px;border-radius:3px;white-space:nowrap}.badge{background:var(--soft);color:var(--mute);font-weight:400}
.tag.added{background:var(--addl);color:#fff}.tag.removed{background:var(--dell);color:#fff}.tag.changed{background:var(--chgl);color:#1d1500}.tag.moved{background:var(--soft);color:var(--mute)}
@media (prefers-color-scheme:dark){.tag.added,.tag.removed{color:#10161a}}
.legend{list-style:none;display:flex;flex-wrap:wrap;gap:4px 18px;margin:0 0 10px;padding:0;font-size:13px;color:var(--mute)}.legend i{display:inline-block;width:12px;height:12px;border-radius:2px;margin-right:6px;vertical-align:-1px;border:1px solid}
i.mod,i.changed{background:var(--chg);border-color:var(--chgl)}i.new{background:var(--new);border-color:var(--newl)}i.gone,i.removed{background:var(--del);border-color:var(--dell)}i.added{background:var(--add);border-color:var(--addl)}i.none,i.same{background:var(--soft);border-color:var(--line)}
.map{position:relative;height:380px;margin:0 -2px}.file{position:absolute;padding:2px}.pair{min-width:0;overflow-wrap:anywhere}.fname{height:22px;padding-right:8px;font-size:12px;color:var(--mute);display:flex;gap:8px;justify-content:space-between;white-space:nowrap;overflow:hidden}.fname span:first-child{overflow:hidden;text-overflow:ellipsis}
.cells{position:relative;height:calc(100% - 22px)}.cell{position:absolute;border:2px solid var(--bg);border-radius:6px;padding:6px 9px;overflow:hidden;font-size:12px;line-height:1.45;text-decoration:none;display:block}
.cell b{display:block;font-size:13px;overflow-wrap:anywhere}.cell span{display:block}.cell .mark{font-weight:650}
.cell.mod{background:var(--chg);color:var(--chgt)}.cell.new{background:var(--new);color:var(--newt)}.cell.gone{background:var(--del);color:var(--delt)}.cell.none{background:var(--soft);color:var(--mute)}
a.cell:hover{outline:2px solid var(--ink);outline-offset:-3px}.cell.on{outline:3px solid var(--ink);outline-offset:-4px}a:focus-visible,.panel:focus-visible,summary:focus-visible{outline:3px solid var(--link);outline-offset:2px}
.detail{display:grid;grid-template-columns:250px minmax(0,1fr);gap:24px;margin:20px 0 64px}nav h3{margin-top:0}nav ol{list-style:none;margin:0;padding:0}.js nav{position:sticky;top:12px;align-self:start;max-height:calc(100vh - 24px);overflow:auto}
nav a{display:block;padding:7px 10px;border-radius:5px;color:inherit;text-decoration:none;font-size:13px;line-height:1.45;overflow-wrap:anywhere}nav small{display:block;color:var(--mute)}nav a:hover{background:var(--soft)}nav a.on{background:var(--ink);color:var(--bg)}nav a.on small{color:inherit}
.panel{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:20px 24px 24px;margin-bottom:24px;scroll-margin-top:12px}.panel:focus{outline:none}.panel h3{margin:0;font-size:18px;overflow-wrap:anywhere}.panel>.sub{margin:4px 0 12px;overflow-wrap:anywhere}.js .panel:not(.on){display:none}
.sig{line-height:2}.chips{list-style:none;display:flex;flex-wrap:wrap;gap:8px;margin:0;padding:0}.chips li{background:var(--soft);border-radius:4px;padding:3px 10px;font-size:13px;font-variant-numeric:tabular-nums}
.cands{margin:0;padding-left:20px}
.flow{min-width:min-content;padding:4px 2px 8px}.cap{font-size:12px;color:var(--mute);margin-left:14px}
.seq{list-style:none;margin:0;padding:0}.seq>li{position:relative;padding-top:14px}.seq>li::before{content:"";position:absolute;left:22px;top:0;height:14px;border-left:2px solid var(--line)}
.node{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 8px;border:1px solid var(--line);background:var(--card);border-radius:5px;padding:6px 10px;width:fit-content;max-width:100%;min-width:180px}
.node code,.node del,.node ins{min-width:0;flex:0 1 auto}.kind{font-size:12px;color:var(--mute);white-space:nowrap}.line{font-size:12px;color:var(--mute);margin-left:auto;padding-left:8px;white-space:nowrap}
.node.added{background:var(--add);border-color:var(--addl)}.node.removed{background:var(--del);border-color:var(--dell)}.node.removed code{text-decoration:line-through}.node.changed{background:var(--chg);border-color:var(--chgl)}
.node.fold{border-style:dashed;background:transparent;color:var(--mute);font-size:13px}.node.k-condition{border-width:2px;border-radius:16px;padding-inline:16px}
.branches{display:flex;gap:16px;margin-left:22px;padding-top:12px;border-left:2px solid var(--line);padding-left:14px}.branch{flex:1 1 auto;min-width:150px;border-top:2px solid var(--line);padding-top:4px}
.branches.added>.branch:first-child{border-top-color:var(--addl)}.branches.removed>.branch:first-child{border-top-color:var(--dell)}
.inside{margin-left:22px;padding:8px 0 2px 14px;border-left:2px solid var(--line)}.inside.added{border-left-color:var(--addl)}.inside.removed{border-left-color:var(--dell)}
.blabel{font-size:12px;color:var(--mute)}.tail{font-size:12px;color:var(--mute);margin:6px 0 0 14px}.tail::before{content:"↓ "}.tail.end::before{content:"■ "}.tail.end{color:var(--ink);font-weight:650}
.access{width:auto;min-width:min(100%,520px)}.access th,.access td{padding:6px 16px 6px 0}.access tbody th{font:13px var(--mono);overflow-wrap:anywhere}.acc{display:inline-block;margin-right:6px;padding:0 7px;border-radius:3px;background:var(--soft);font-size:13px}.acc.added{background:var(--add);color:var(--addt);font-weight:650}.acc.removed{background:var(--del);color:var(--delt);font-weight:650}
details{margin:10px 0}summary{cursor:pointer}
@media (max-width:760px){.wrap{padding:0 14px}.detail{grid-template-columns:minmax(0,1fr)}.js nav{position:static;max-height:none}.panel{padding:16px 14px}.mapbox{overflow-x:auto}.map{min-width:820px}}
@media (prefers-reduced-motion:reduce){html{scroll-behavior:auto}}
"""

JS = """
(function(){var panels=[].slice.call(document.querySelectorAll('.panel'));if(!panels.length)return;
document.documentElement.classList.add('js');
function show(id,move){var hit=panels.some(function(p){return p.id===id});if(!hit)id=panels[0].id;
panels.forEach(function(p){p.classList.toggle('on',p.id===id)});
[].forEach.call(document.querySelectorAll('[data-fn]'),function(a){var on=a.getAttribute('data-fn')===id;a.classList.toggle('on',on);if(on)a.setAttribute('aria-current','true');else a.removeAttribute('aria-current')});
if(move&&hit){var p=document.getElementById(id);p.scrollIntoView();p.focus({preventScroll:true})}}
window.addEventListener('hashchange',function(){show(location.hash.slice(1),true)});show(location.hash.slice(1),!!location.hash)})();
"""
