"""report.json の辞書から、外部通信なしで開ける index.html を作る。

中身はすべて静的なHTMLとして出力し、スクリプトは関数の切り替えだけに使う。
"""
from __future__ import annotations

from html import escape
from pathlib import Path

from .behavior import groups, passed, when_text
from .flowchart import views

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
    items = groups(functions)
    sheets = [("変わる動き", "h-diff", _diff_title(items, functions), _table(items, functions, r["summary"].get("unclassified", 0)))]
    if functions:
        detail = f'<div class="detail">{_nav(functions)}<div class="panels">{"".join(_panel(f, r) for f in functions)}</div></div>'
        sheets.append(("処理の流れ", "h-flow", "変わった関数の処理を、上から順に追えます", detail))
    if r["files"]:
        sheets.append(("変更の場所", "h-map", _map_title(r), _map(r)))
    if r["warnings"]:
        paths = {w["path"] for w in r["warnings"] if w.get("path")}
        where = f"{len(paths)}ファイルに" if paths else ""
        sheets.append(("未確認の範囲", "h-warn", f"{where}読み取れていない変更があります", _warnings(r["warnings"])))
    links = "".join(f'<a href="#{i}">{e(name)}</a>' for name, i, _, _ in sheets)
    body = [f'<header class="bar"><nav aria-label="ページ内"><a href="#top">Behavioral Diff</a>{links}</nav></header>',
            f'<main id="top"><div class="cover"><p class="shas">{_revision(cmp_, "before")}<span aria-hidden="true">→</span>'
            f'{_revision(cmp_, "after")}</p><h1>{e(title)}</h1>{_summary(r)}</div>',
            *[f'<section class="sheet" id="{i}" aria-labelledby="{i}-t"><span class="num" aria-hidden="true">{n:02}</span>'
              f'<h2 id="{i}-t">{heading}</h2>{content}</section>' for n, (_, i, heading, content) in enumerate(sheets, 1)],
            "</main>"]
    return (f'<!doctype html>\n<html lang="ja"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1"><title>{e(title)}</title>'
            f"<style>{CSS}</style></head><body>{''.join(body)}<script>{JS}</script></body></html>\n")


def _places(items: list) -> int:
    return len({r.function["id"] for g in items for r in g.rows})


def _diff_title(items: list, functions: list) -> str:
    if not functions:
        return "読み取れた範囲に、関数の変更はありません"
    some = [g for g in items if g.when]
    always = _places([g for g in items if not g.when])
    if not some:
        return f"条件によらず、{always}か所の動きが変わります"
    tail = f"り、条件によらず{always}か所が変わります" if always else "ります"
    return f"{len(some)}つの条件で、{_places(some)}か所の動きが変わ{tail}"


def _map_title(r: dict) -> str:
    by_id = {f["id"]: f for f in r["functions"]}
    sizes = {f["path"]: sum(_lines(by_id[i]) for i in f["functions"] if i in by_id) for f in r["files"]}
    top = max(sizes, key=sizes.get)
    if len(sizes) == 1:
        return f"変更は {code(top.rpartition('/')[2])} だけにあります"
    most = f"、{code(top.rpartition('/')[2])} が最も多く変わっています" if sizes[top] else "あります"
    return f"変更は{len(sizes)}ファイルに" + (f"あり{most}" if sizes[top] else most)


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


def _revision(cmp_: dict, side: str) -> str:
    sha, label = cmp_.get(side) or "", cmp_.get(side + "_label") or ""
    name = {"before": "変更前", "after": "変更後"}[side]
    return f"<span>{name} {code(sha[:10])} {e(label)}</span>"


def _summary(r: dict) -> str:
    s = r["summary"]
    items = [("変更した関数", s["changed"], ""), ("新しい関数", s["added"], ""), ("削除した関数", s["removed"], "")]
    if s.get("unclassified"):
        items.append(("分類できない変更", s["unclassified"], "warn"))
    items.append(("解析できた単位", f'{s["units_ok"]}<small> / {s["units_total"]}</small>', "warn" if s.get("units_failed") else ""))
    cells = "".join(f'<div class="{c}"><dt>{k}</dt><dd>{v}</dd></div>' for k, v, c in items)
    return f'<dl class="summary">{cells}</dl><p class="basis">変更前と変更後のコードを読み比べた結果です。プログラムは実行していません。</p>'


def _warnings(warnings: list) -> str:
    if not warnings:
        return ""
    kinds: dict = {}
    for w in warnings:
        kinds.setdefault((w["kind"], w.get("message")), []).append(w)
    out = []
    for (kind, message), same in kinds.items():
        rows = "".join(f'<li>{code(w["path"]) if w.get("path") else ""}{_warning_detail(w)}</li>' for w in same
                       if w.get("path") or w.get("detail"))
        out.append(f'<div class="warn-card"><b>{e(WARNING.get(kind, kind))}</b><p>{e(message)}</p><ul>{rows}</ul></div>')
    return f'<div class="warnings">{"".join(out)}</div>'


def _warning_detail(w: dict) -> str:
    return f'<div class="sub">{e(w["detail"])}</div>' if w.get("detail") else ""


# ---------------------------------------------------------------- 動作差分の表

def _table(items: list, functions: list, unclassified: int = 0) -> str:
    if not functions:
        if unclassified:
            return f'<p>分類できない変更のある関数が{unclassified}件あります。差の内容は表示できません。</p>'
        return ""
    return "".join(map(_group, items))


def _say(text: str) -> str:
    """`…` をコードとして表示する。"""
    return "".join(code(part) if i % 2 else e(part) for i, part in enumerate(text.split("`")))


def _link(f: dict) -> str:
    return f'<a href="#{e(f["id"])}">{_breakable(f["label"])}</a>'


def _group(g) -> str:
    """全体図（きっかけ → 条件 → 変わる場所）と、場所ごとの変更前・変更後。"""
    order = list(dict.fromkeys(r.function["id"] for r in g.rows))
    places = [[r for r in g.rows if r.function["id"] == key] for key in order]
    title = _say(when_text(g.when)) if g.when else "条件によらず"
    figure = ""
    if g.when:
        causes = "".join(f'<li>{_link(r.function)}<small>{_say(when_text(r.when))}</small></li>' for r in g.causes)
        causes = f'<div><span class="cap">きっかけ（推定）</span><ul>{causes}</ul></div>' if causes else ""
        ends = "".join(f'<li><i>{n}</i>{_breakable(_cell_name(p[0].function))}</li>' for n, p in enumerate(places, 1))
        figure = (f'<div class="io{"" if causes else " two"}">{causes}<div class="hub"><span class="cap">条件</span>'
                  f'<b>{title}</b></div><div><span class="cap">動きが変わる場所</span><ol>{ends}</ol></div></div>')
    cards = ""
    for n, same in enumerate(places, 1):
        f = same[0].function
        raw = "、".join(dict.fromkeys(_say(r.raw) for r in same if r.raw))
        raw = f'<small>コードでの条件：{raw}</small>' if raw else ""
        rows = "".join(f'<div class="was">{_acts(r.before)}</div><div class="now">{_acts(r.after)}</div>' for r in same)
        cards += (f'<li><div class="place"><i>{n}</i><div>{_link(f)}{_badge(f)}{raw}</div></div>'
                  f'<div class="pairs"><span class="cap">変更前</span><span class="cap">変更後</span>{rows}</div></li>')
    values = "".join(f'<li>{code(r.node["after"]["text"])}<small>{_link(r.function)}</small></li>' for r in reversed(g.values))
    if values:
        values = (f'<details><summary>この条件の値が決まるまで（{len(g.values)}か所）</summary><ul class="values">{values}</ul>'
                  f"<p>同じ名前の代入と引数をたどって、つながりを推定しています。</p></details>")
    heading = "" if g.when else "<h3>条件によらず変わる場所</h3>"
    return f'<div class="story">{heading}{figure}<ol class="places">{cards}</ol>{values}</div>'


def _acts(items: list) -> str:
    return '<ul class="plain">' + "".join(f"<li>{_say(t)}</li>" for t in items) + "</ul>"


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
    return f'{legend}<div class="mapbox"><div class="map">{"".join(out)}</div></div>'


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
    return f'<nav class="fnav" aria-label="変更した関数"><ol>{items}</ol></nav>'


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
    flow = (_flow(f) if f["flow"] else '<p class="empty">処理の中身に差はありません。</p>') \
        if "paths" in caps else '<p class="empty">処理の流れは現在は未対応です。</p>'
    side = _candidates(f, caps) + _accesses(f, caps, labels)
    return (f'<article class="panel" id="{e(f["id"])}" tabindex="-1"><h3>{_breakable(f["label"])}{_badge(f)}</h3>'
            f'<ul class="chips">{"".join(f"<li>{e(c)}</li>" for c in chips)}</ul>{signature}'
            f'<div class="flowrow"><div class="diagram">{flow}'
            f'<ul class="legend"><li><i class="added"></i>追加</li><li><i class="removed"></i>削除</li>'
            f'<li><i class="changed"></i>変更</li><li><i class="same"></i>変更なし</li></ul></div>'
            f'<div class="side">{side}<h4>コードの場所</h4><p class="sub">{_ranges(f)}</p></div></div></article>')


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


def _flow(f: dict) -> str:
    """流れの図。新旧とも中身があれば、片方の版だけの図にも切り替えられる。"""
    charts = views(f["flow"])
    if not (f["before"] and f["after"]):
        charts = charts[:1]
    name = f"view-{e(f['id'])}"
    tabs = [f'<input type="radio" name="{name}" id="{name}-{i}"{"" if i else " checked"}>'
            f'<label for="{name}-{i}">{title}</label>' for i, (title, _) in enumerate(charts)] if len(charts) > 1 else []
    return f'<div class="views">{"".join(tabs)}{"".join(f"<div class=view>{svg}</div>" for _, svg in charts)}</div>'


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
:root{--bg:#eef2fb;--line:#dde4f6;--ink:#25304b;--mute:#5d6886;--card:#fff;--soft:#f4f7fd;--link:#1f6fb8;--main:#2f8fe0;--main-ink:#fff;--hub:#1f6fb8;--main-mid:#9fd0f5;--main-pale:#dcefff;
--mark:#ffe066;--mark-pale:#fff6c9;--add:#dcf3e2;--addl:#2c8a4b;--addt:#14572b;--del:#fbe3e1;--dell:#c24a40;--delt:#8a231b;--chg:#fff0c7;--chgl:#b98308;--chgt:#6b4a00;
--new:#dcefff;--newl:#2f8fe0;--newt:#174f84;--shade:rgba(37,48,75,.07);--sans:"Zen Kaku Gothic New","BIZ UDPGothic","Yu Gothic UI","Hiragino Sans",sans-serif;--mono:"Cascadia Code",Consolas,"BIZ UDGothic",monospace}
@media (prefers-color-scheme:dark){:root{--bg:#121722;--line:#323c54;--ink:#e7ecf8;--mute:#a3afca;--card:#1b2231;--soft:#242d40;--link:#8cc6f7;--main:#58a9ec;--hub:#1f5f9c;--main-mid:#3b6f9f;--main-pale:#1d3b58;
--mark:#d9b93a;--mark-pale:#3b3518;--add:#17382a;--addl:#4aa870;--addt:#a9e3bf;--del:#45211f;--dell:#d8695f;--delt:#f6b9b3;--chg:#3f3212;--chgl:#cf9d2c;--chgt:#f3d58c;--new:#1d3b58;--newl:#58a9ec;--newt:#b5d6f7;--shade:transparent}}
*{box-sizing:border-box}html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--ink);font:500 16px/1.7 var(--sans)}
a{color:var(--link)}code,del,ins,.chart .code{font-variant-ligatures:none}code,del,ins{font-family:var(--mono);font-size:.9em;overflow-wrap:anywhere}small{font-size:13px;color:var(--mute);font-weight:500}
.bar{position:sticky;top:0;z-index:5;background:var(--card);border-bottom:1px solid var(--line)}.bar nav{max-width:1200px;margin:0 auto;display:flex;flex-wrap:wrap;gap:2px 6px;padding:8px 24px;font-weight:700;font-size:15px}
.bar a{text-decoration:none;color:var(--mute);padding:5px 12px;border-radius:999px}.bar a:first-child{color:var(--ink);margin-right:auto;padding-left:0}.bar a:hover{color:var(--link)}
main{max-width:1200px;margin:0 auto;padding:36px 24px 60px}
.cover{margin:0 0 92px}.cover h1{font-size:36px;line-height:1.4;margin:4px 0 24px;overflow-wrap:anywhere;text-wrap:balance}.shas{display:flex;flex-wrap:wrap;gap:4px 12px;margin:0;color:var(--mute);font-size:14px}
.summary{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:12px;margin:0}.summary div{background:var(--card);border-radius:18px;padding:14px 20px}.summary dt{font-size:14px;color:var(--mute);font-weight:700}.summary dd{margin:0;font-size:32px;font-weight:700;line-height:1.3}.summary dd small{font-size:18px}
.summary .warn{background:var(--mark-pale)}.basis{margin:14px 0 0;color:var(--mute);font-size:15px}
.sheet{position:relative;background:var(--card);border-radius:0 26px 26px 26px;padding:28px 36px 36px;margin:0 0 92px;scroll-margin-top:112px;box-shadow:0 10px 34px var(--shade)}
.num{position:absolute;left:0;top:-45px;height:46px;min-width:98px;background:var(--card);border-radius:20px 20px 0 0;display:flex;align-items:center;justify-content:center;font-size:28px;font-weight:700;color:var(--main)}
.sheet h2{font-size:26px;line-height:1.5;margin:0 0 26px;padding-bottom:16px;border-bottom:2px solid var(--ink);overflow-wrap:anywhere;text-wrap:balance}h3{font-size:19px;margin:0 0 12px;overflow-wrap:anywhere}h4{font-size:16px;margin:24px 0 8px}h4 small{margin-left:8px}
.sub,.empty{color:var(--mute);font-size:14px;overflow-wrap:anywhere}.cap{display:block;font-size:13px;font-weight:700;color:var(--mute)}
.story+.story{margin-top:48px}
.io{display:grid;grid-template-columns:1fr 1fr 1fr;gap:42px;align-items:stretch;margin:0 0 28px}.io.two{grid-template-columns:1fr 1fr}.io>div{position:relative;min-width:0;border:2px solid var(--main-mid);border-radius:18px;padding:14px 18px;display:flex;flex-direction:column;justify-content:center}
.io .hub{background:var(--hub);border-color:var(--hub);color:#fff}.io .hub .cap{color:#dcefff}.io .hub b{font-size:18px;line-height:1.6;overflow-wrap:anywhere}
.io>div+div::before{content:"→";position:absolute;left:-36px;top:calc(50% - 20px);color:var(--main);font-size:26px;line-height:40px;font-weight:700}
.io ul,.io ol{list-style:none;margin:8px 0 0;padding:0;display:grid;gap:10px}.io li{font-weight:700;line-height:1.5;overflow-wrap:anywhere}.io ul small{display:block}.io ol li{display:grid;grid-template-columns:30px 1fr;align-items:start}
.io i,.place i{font-style:normal;width:24px;height:24px;border-radius:50%;background:var(--main-pale);color:var(--link);font-size:14px;font-weight:700;display:inline-flex;align-items:center;justify-content:center}
.places{list-style:none;margin:0;padding:0;display:grid;gap:16px}.places>li{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,2.2fr);gap:12px 24px;background:var(--soft);border-radius:18px;padding:16px 20px}
.place{display:grid;grid-template-columns:34px 1fr;align-items:start}.place a{font-weight:700;overflow-wrap:anywhere}.place small{display:block;margin-top:2px}
.pairs{display:grid;grid-template-columns:1fr 1fr;gap:6px 12px}.was,.now{border-radius:12px;padding:10px 14px;background:var(--card);min-width:0;font-size:15px}.was{color:var(--mute)}.now{background:var(--main-pale);font-weight:700}.now code{font-weight:600}
.plain{list-style:none;margin:0;padding:0}.plain li+li{margin-top:4px}
.values{margin:8px 0;padding-left:20px}.values small{margin-left:10px}.story details p{font-size:14px;color:var(--mute);margin:4px 0}
.warnings{display:grid;gap:16px}.warn-card{background:var(--mark-pale);border-radius:18px;padding:16px 20px}.warn-card b{font-size:17px}.warn-card p{margin:2px 0 6px}.warn-card ul{margin:0;padding-left:20px}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%}th,td{text-align:left;vertical-align:top;padding:8px 12px;border-bottom:1px solid var(--line)}thead th{font-size:13px;color:var(--mute)}
del{color:var(--delt);background:var(--del);text-decoration:none;padding:1px 4px;border-radius:3px}ins{color:var(--addt);background:var(--add);text-decoration:none;padding:1px 4px;border-radius:3px}
.badge{display:inline-block;font-size:12px;line-height:1.6;padding:0 8px;border-radius:999px;background:var(--main-pale);color:var(--link);font-weight:700;white-space:nowrap}
.legend{list-style:none;display:flex;flex-wrap:wrap;gap:4px 18px;margin:0 0 12px;padding:0;font-size:14px;color:var(--mute);font-weight:700}.legend i{display:inline-block;width:14px;height:14px;border-radius:4px;margin-right:6px;vertical-align:-2px;border:2px solid}.diagram .legend{margin:14px 0 0;justify-content:center}
i.mod,i.changed{background:var(--chg);border-color:var(--chgl)}i.new{background:var(--new);border-color:var(--newl)}i.gone,i.removed{background:var(--del);border-color:var(--dell)}i.added{background:var(--add);border-color:var(--addl)}i.none,i.same{background:var(--soft);border-color:var(--mute)}
.map{position:relative;height:400px}.file{position:absolute;padding:3px}.fname{height:22px;padding:0 8px 0 2px;font-size:13px;color:var(--mute);display:flex;gap:8px;justify-content:space-between;white-space:nowrap;overflow:hidden}.fname span:first-child{overflow:hidden;text-overflow:ellipsis}
.cells{position:relative;height:calc(100% - 22px)}.cell{position:absolute;border:2px solid var(--card);border-radius:14px;padding:8px 11px;overflow:hidden;font-size:13px;line-height:1.45;text-decoration:none;display:block}
.cell b{display:block;font-size:15px;overflow-wrap:anywhere}.cell span{display:block}.cell .mark{font-weight:700}
.cell.mod{background:var(--chg);color:var(--chgt)}.cell.new{background:var(--new);color:var(--newt)}.cell.gone{background:var(--del);color:var(--delt)}.cell.none{background:var(--soft);color:var(--mute)}
a.cell:hover{outline:2px solid var(--ink);outline-offset:-3px}.cell.on{outline:3px solid var(--ink);outline-offset:-4px}a:focus-visible,summary:focus-visible{outline:3px solid var(--link);outline-offset:2px}
.detail{display:grid;grid-template-columns:240px minmax(0,1fr);gap:28px}.panels{min-width:0}.fnav ol{list-style:none;margin:0;padding:0;display:grid;gap:4px}.js .fnav{position:sticky;top:70px;align-self:start;max-height:calc(100vh - 90px);overflow:auto}
.fnav a{display:block;padding:8px 12px;border-radius:12px;color:inherit;text-decoration:none;font-size:14px;line-height:1.45;overflow-wrap:anywhere}.fnav small{display:block}.fnav a:hover{background:var(--soft)}.fnav a.on{background:var(--main-pale);color:var(--link);font-weight:700}
.panel{scroll-margin-top:76px;margin-bottom:32px}.panel:focus{outline:none}.panel h3{font-size:21px;margin:0 0 8px}.js .panel:not(.on){display:none}
.flowrow{display:grid;grid-template-columns:minmax(0,1.7fr) minmax(0,1fr);gap:28px;margin-top:16px}.diagram{background:var(--soft);border-radius:20px;padding:18px;min-width:0}.side>h4:first-child{margin-top:0}
.sig{line-height:2;margin:10px 0}.chips{list-style:none;display:flex;flex-wrap:wrap;gap:8px;margin:0;padding:0}.chips li{background:var(--soft);border-radius:999px;padding:3px 14px;font-size:14px;font-weight:700}
.cands{margin:0;padding-left:20px}
.views{display:flex;flex-wrap:wrap}.views>input{position:absolute;opacity:0;pointer-events:none}.views>label{order:0;border:1px solid var(--line);padding:4px 12px;font-size:13px;cursor:pointer;margin-right:-1px}
.views>label:first-of-type{border-radius:5px 0 0 5px}.views>label:last-of-type{border-radius:0 5px 5px 0}.views>input:checked+label{background:var(--ink);color:var(--bg);border-color:var(--ink)}.views>input:focus-visible+label{outline:3px solid var(--link);outline-offset:2px}
.view{order:1;flex:0 0 100%;min-width:0;overflow-x:auto;padding:14px 0 4px}.views>input~.view{display:none}.views>input:nth-of-type(1):checked~.view:nth-of-type(1),.views>input:nth-of-type(2):checked~.view:nth-of-type(2),.views>input:nth-of-type(3):checked~.view:nth-of-type(3){display:block}
.chart{display:block;margin:0 auto;max-width:none;fill:var(--ink)}.chart .n>rect,.chart .n>path{fill:var(--card);stroke:var(--mute);stroke-width:1.2}
.chart .added>rect,.chart .added>path{fill:var(--add);stroke:var(--addl);stroke-width:2}.chart .removed>rect,.chart .removed>path{fill:var(--del);stroke:var(--dell);stroke-width:2;stroke-dasharray:6 4}.chart .changed>rect,.chart .changed>path{fill:var(--chg);stroke:var(--chgl);stroke-width:2}
.chart .n.fold>rect{fill:none;stroke:var(--line);stroke-dasharray:4 4}.chart .n.cap>rect{fill:var(--soft);stroke:none}.chart .frame>rect{fill:none;stroke:var(--mute);stroke-width:1;stroke-dasharray:3 4}
.chart .code{font-family:var(--mono);font-size:12.5px}.chart .removed .code,.chart .old{text-decoration:line-through}.chart.single .removed .code{text-decoration:none}.chart .old{fill:var(--delt)}.chart .new{fill:var(--addt)}.chart .hit{font-weight:700}
.chart .tag{font-size:12px;font-weight:650}.chart .added .tag{fill:var(--addt)}.chart .removed .tag{fill:var(--delt)}.chart .changed .tag{fill:var(--chgt)}.chart .moved .tag,.chart .same .tag{fill:var(--mute);font-weight:400}
.chart .where,.chart .note{font-size:12px;fill:var(--mute)}.chart .label{font-size:12.5px;font-weight:650}.chart .label.added{fill:var(--addt)}.chart .label.removed{fill:var(--delt)}.chart .ending{font-size:12px;font-weight:650}
.chart .edge{fill:none;stroke:var(--mute);stroke-width:1.5}.chart .tip{fill:var(--mute)}.chart .edge.added{stroke:var(--addl);stroke-width:2}.chart .tip.added{fill:var(--addl)}.chart .edge.removed{stroke:var(--dell);stroke-width:2;stroke-dasharray:6 4}.chart .tip.removed{fill:var(--dell)}.chart .edge.aside{stroke-dasharray:2 4}
.access{width:auto;min-width:min(100%,520px)}.access th,.access td{padding:6px 16px 6px 0}.access tbody th{font:13px var(--mono);overflow-wrap:anywhere}.acc{display:inline-block;margin-right:6px;padding:0 7px;border-radius:3px;background:var(--soft);font-size:13px}.acc.added{background:var(--add);color:var(--addt);font-weight:650}.acc.removed{background:var(--del);color:var(--delt);font-weight:650}
details{margin:10px 0}summary{cursor:pointer}
@media (max-width:1040px){.flowrow{grid-template-columns:minmax(0,1fr)}}
@media (max-width:820px){.detail,.places>li{grid-template-columns:minmax(0,1fr)}.js .fnav{position:static;max-height:none}.fnav ol{grid-template-columns:repeat(auto-fill,minmax(200px,1fr))}.io,.io.two{grid-template-columns:minmax(0,1fr);gap:40px}.io>div+div::before{content:"↓";left:calc(50% - 13px);top:-40px}
.bar{position:static}main{padding:24px 14px 40px}.sheet{padding:22px 18px 26px;scroll-margin-top:60px}.sheet h2{font-size:22px}.cover h1{font-size:28px}.mapbox{overflow-x:auto}.map{min-width:820px}.diagram{padding:12px}.bar nav{padding:8px 14px}}
@media (max-width:480px){.summary{grid-template-columns:1fr 1fr}.was,.now{padding:9px 10px}.places>li{padding:14px}}
.cover h1,.sheet h2{word-break:auto-phrase}
@media (prefers-reduced-motion:reduce){html{scroll-behavior:auto}}
"""

JS = """
(function(){var panels=[].slice.call(document.querySelectorAll('.panel'));if(!panels.length)return;
document.documentElement.classList.add('js');
function show(id,move){var hit=panels.some(function(p){return p.id===id});if(!hit){if(document.querySelector('.panel.on'))return;id=panels[0].id}
panels.forEach(function(p){p.classList.toggle('on',p.id===id)});
[].forEach.call(document.querySelectorAll('[data-fn]'),function(a){var on=a.getAttribute('data-fn')===id;a.classList.toggle('on',on);if(on)a.setAttribute('aria-current','true');else a.removeAttribute('aria-current')});
if(move&&hit){var p=document.getElementById(id);p.scrollIntoView();p.focus({preventScroll:true})}}
window.addEventListener('hashchange',function(){show(location.hash.slice(1),true)});show(location.hash.slice(1),!!location.hash)})();
"""
