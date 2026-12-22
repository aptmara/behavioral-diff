"""report.json の辞書から、外部通信なしで開ける index.html を作る。

中身はすべて静的なHTMLとして出力し、スクリプトは関数の切り替えだけに使う。
"""
from __future__ import annotations

from html import escape
from pathlib import Path

from . import outside
from .behavior import groups, passed, when_text
from .declared import SAME_DISPLAY, inactive_text, signature_texts
from .flowchart import NOTICE_KINDS, views

MATCH = {"added": ("new", "新規関数"), "removed": ("gone", "削除した関数"), "ambiguous": ("mod", "対応が曖昧")}
WARNING = {"unit_failed": "解析できず", "before_failed": "変更前を解析できず", "unsupported_language": "未対応言語",
           "config_changed": "構成の変更", "outside_changed": "関数外・無効部分の変更", "unresolved_file": "対象を特定できず",
           "outside_unknown": "関数外を比較できず", "input_unchecked": "未確認の入力",
           "file_one_sided": "片方の版だけが読み込むファイル",
           "unit_one_sided": "片方の版にだけある解析単位", "unclassified_changed": "分類できない変更",
           "not_analyzed": "解析していないもの", "context_failed": "変更の流れの図を作れず"}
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
        outside.page(r),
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


def _warnings_title(warnings: list) -> str:
    lost = sum(w.get("kind") not in NOTICE_KINDS for w in warnings)
    return f"未確認の範囲 {lost}件" if lost else f"注意 {len(warnings)}件"


def _warnings(warnings: list) -> str:
    if not warnings:
        return ""
    rows = "".join(
        f'<li><b>{e(WARNING.get(w["kind"], w["kind"]))}</b> {code(w["path"]) if w.get("path") else ""} '
        f'{e(w.get("message"))}{_warning_detail(w)}</li>' for w in warnings)
    return (f'<details class="warnings"{" open" if len(warnings) <= 6 else ""}>'
            f"<summary>{_warnings_title(warnings)}</summary><ul>{rows}</ul></details>")


def _warning_detail(w: dict) -> str:
    return f'<div class="sub">{e(w["detail"])}</div>' if w.get("detail") else ""


# ---------------------------------------------------------------- 動作差分の表

def _table(functions: list, unclassified: int = 0) -> str:
    if not functions:
        if unclassified:
            return f'<p class="empty">分類できない変更のある関数が{unclassified}件あります。差の内容は表示できません。</p>'
        return '<p class="empty">解析できた範囲に、関数の変更はありません。</p>'
    items = groups(functions)
    guessed = any(row.raw for g in items for row in g.rows) or any(g.causes or g.values for g in items)
    note = '<p class="note">条件ときっかけは、このPRで変わった代入や引数を、同じ名前でたどってまとめた推定です。</p>' if guessed else ""
    return note + "".join(map(_group, items))


def _say(text: str) -> str:
    """`…` をコードとして表示する。"""
    return "".join(code(part) if i % 2 else e(part) for i, part in enumerate(text.split("`")))


def _link(f: dict) -> str:
    return f'<a href="#{e(f["id"])}">{_breakable(f["label"])}</a>'


def _group(g) -> str:
    causes = "".join(f'<li>{_link(r.function)} で {_say(when_text(r.when))}、{"、".join(map(code, passed(r)))} を渡すようになった</li>' for r in g.causes)
    if causes:
        causes = f'<div class="cause"><b>きっかけ</b><ul>{causes}</ul></div>'
    rows = ""
    order = list(dict.fromkeys(r.function["id"] for r in g.rows))
    for same in ([r for r in g.rows if r.function["id"] == key] for key in order):
        f = same[0].function
        raw = "、".join(dict.fromkeys(_say(r.raw) for r in same if r.raw))
        raw = f'<div class="sub">コードでは {raw}</div>' if raw else ""
        first = f'<th scope="rowgroup" rowspan="{len(same)}" title="{e(_place(f))}">{_link(f)}{_badge(f)}{raw}</th>'
        for i, r in enumerate(same):
            rows += (f'<tr>{first if not i else ""}<td class="was">{_acts(r.before)}</td>'
                     f'<td class="now">{_acts(r.after)}</td></tr>')
    values = "".join(f'<li>{code(r.node["after"]["text"])} <span class="sub">{_link(r.function)}</span></li>'
                     for r in reversed(g.values))
    if values:
        values = f"<details><summary>条件の値が決まるところ（{len(g.values)}件）</summary><ul>{values}</ul></details>"
    title = _say(when_text(g.when)) if g.when else "条件によらず変わる動き"
    return (f'<section class="story"><h3>{title}</h3>{causes}<div class="scroll"><table class="diffs"><thead><tr><th>どこで</th>'
            f"<th>変更前</th><th>変更後</th></tr></thead><tbody>{rows}</tbody></table></div>{values}</section>")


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
        items = len(file.get("outside_changes") or []) + int(file.get("outside_omitted") or 0)
        beyond = [f"関数の外 {items}件"] if items else []
        if not cells:
            found = beyond + (["分類できない変更"] if hidden else []) + (["関数外・無効部分の内訳のない変更" if items else "関数外・無効部分の変更"] if file.get("outside_changed") else [])
            if file["path"] in unknown:
                found.append("関数外は比較できず")
            reason = "解析できず" if not file["analyzed"] else "・".join(found) or "関数の変更なし"
            inner.append(f'<div class="cell none" style="inset:0"><span>{reason}</span></div>')
        name = file["path"].rpartition("/")[2]
        count = len(file["unchanged_functions"])
        notes = (beyond if cells else []) + ([f"分類できない変更 {hidden}"] if hidden and cells else []) + ([f"変更なし {count}"] if count else [])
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
    signature, texts = "", signature_texts(f)
    if texts and texts[0] != texts[1]:
        signature = f'<p class="sig"><del>{e(texts[0])}</del><br><ins>{e(texts[1])}</ins></p>'
    elif texts:
        signature = f'<p class="sig">{SAME_DISPLAY}</p>'
    hidden = inactive_text(f)
    hidden = f'<p class="sub">この図に出ていない変更: {_say(hidden)}</p>' if hidden else ""
    flow = (_flow(f) if f["flow"] else '<p class="empty">処理の中身に差はありません。</p>') \
        if "paths" in caps else '<p class="empty">処理の流れは現在は未対応です。</p>'
    return (f'<article class="panel" id="{e(f["id"])}" tabindex="-1"><h3>{_breakable(f["label"])}{_badge(f)}</h3>'
            f'<p class="sub">{e(f["display"])}<br>{_ranges(f)}</p>{signature}'
            f'<ul class="chips">{"".join(f"<li>{e(c)}</li>" for c in chips)}</ul>'
            f'{_candidates(f, caps)}'
            f'<h4>処理の流れ</h4><ul class="legend flowkey"><li><i class="added"></i>追加</li><li><i class="removed"></i>削除</li>'
            f'<li><i class="changed"></i>変更</li><li><i class="same"></i>既存の処理（変更なし）</li></ul>'
            f'{flow}{hidden}'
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
:root{--bg:#eef2fb;--line:#dde4f6;--ink:#25304b;--mute:#5d6886;--card:#fff;--soft:#f4f7fd;--link:#1f6fb8;--hub:#1f6fb8;--main-pale:#dcefff;
--mark-pale:#fff6c9;--add:#dcf3e2;--addl:#2c8a4b;--addt:#14572b;--del:#fbe3e1;--dell:#c24a40;--delt:#8a231b;--chg:#fff0c7;--chgl:#b98308;--chgt:#6b4a00;
--new:#dcefff;--newl:#2f8fe0;--newt:#174f84;--shade:rgba(37,48,75,.07);--sans:"Zen Kaku Gothic New","BIZ UDPGothic","Yu Gothic UI","Hiragino Sans",sans-serif;--mono:"Cascadia Code",Consolas,"BIZ UDGothic",monospace}
@media (prefers-color-scheme:dark){:root{--bg:#121722;--line:#323c54;--ink:#e7ecf8;--mute:#a3afca;--card:#1b2231;--soft:#242d40;--link:#8cc6f7;--hub:#1f5f9c;--main-pale:#1d3b58;
--mark-pale:#3b3518;--add:#17382a;--addl:#4aa870;--addt:#a9e3bf;--del:#45211f;--dell:#d8695f;--delt:#f6b9b3;--chg:#3f3212;--chgl:#cf9d2c;--chgt:#f3d58c;--new:#1d3b58;--newl:#58a9ec;--newt:#b5d6f7;--shade:transparent}}
*{box-sizing:border-box}html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--ink);font:500 16px/1.7 var(--sans)}
.wrap{max-width:1200px;margin:0 auto;padding:0 24px}a{color:var(--link)}code,del,ins,.chart .code{font-variant-ligatures:none}code,del,ins{font-family:var(--mono);font-size:.875em;overflow-wrap:anywhere}
.top{padding:36px 0 0}
h1{font-size:34px;line-height:1.4;margin:0 0 6px;overflow-wrap:anywhere}h2{font-size:25px;line-height:1.5;margin:48px 0 14px}h3{font-size:19px;margin:24px 0 10px}h4{font-size:16px;margin:26px 0 8px}h1,h2{word-break:auto-phrase}
h4 small{font-weight:400;color:var(--mute);margin-left:8px}.sub,.note,.shas,.empty{color:var(--mute);font-size:14px}.note{margin:0 0 12px}
.shas{display:flex;flex-wrap:wrap;gap:4px 12px;margin:0 0 20px}
.summary{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:12px;margin:0}.summary div{background:var(--card);border-radius:18px;padding:14px 20px}.summary dt{font-size:14px;color:var(--mute);font-weight:700}.summary dd{margin:0;font-size:28px;white-space:nowrap;font-weight:700;line-height:1.3;font-variant-numeric:tabular-nums}
.summary .warn{background:var(--mark-pale)}
.warnings{margin:20px 0 0;background:var(--mark-pale);border-radius:18px;padding:14px 20px}.warnings summary{font-weight:700;cursor:pointer}.warnings ul{margin:8px 0 4px;padding-left:20px}
.lines{background:var(--card);border-radius:14px;padding:12px 0;overflow-x:auto;font:13px/1.6 var(--mono);margin:6px 0 20px}.lines span{display:block;padding:0 16px;white-space:pre;width:max-content;min-width:100%;box-sizing:border-box}.lines i{display:inline-block;width:5ch;margin-right:12px;text-align:right;color:var(--mute);font-style:normal;user-select:none}.lines .in{background:var(--add);color:var(--addt)}.lines .out{background:var(--del);color:var(--delt)}h3 small{font-weight:400;color:var(--mute);font-size:14px}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%}th,td{text-align:left;vertical-align:top;padding:10px 12px;border-bottom:1px solid var(--line)}thead th{font-size:14px;color:var(--mute);font-weight:700}
.story{background:var(--card);border-radius:22px;padding:22px 26px;margin:0 0 20px;box-shadow:0 8px 28px var(--shade)}.story h3{margin:0 0 14px;padding-bottom:12px;border-bottom:2px solid var(--ink);line-height:1.6;overflow-wrap:anywhere}
.cause{font-size:15px;margin:0 0 16px;background:var(--soft);border-radius:14px;padding:12px 18px}.cause ul,.story details ul{margin:4px 0;padding-left:20px}.cause li{margin:4px 0}
.diffs{min-width:460px;font-size:15px;table-layout:fixed}.diffs th,.diffs td{overflow-wrap:anywhere}.diffs tr:last-child td{border-bottom:0}.diffs a{font-weight:700}.diffs th{font-weight:400}.diffs thead th:first-child{width:36%}.diffs .was{color:var(--mute)}.diffs .now{background:var(--main-pale);font-weight:700}.diffs thead th:last-child{color:var(--link)}
.plain{list-style:none;margin:0;padding:0}.plain li+li{margin-top:6px}
del{color:var(--delt);background:var(--del);text-decoration:none;padding:1px 4px;border-radius:3px}ins{color:var(--addt);background:var(--add);text-decoration:none;padding:1px 4px;border-radius:3px}
mark{background:none;color:inherit;font-weight:700;text-decoration:underline;text-decoration-thickness:2px;text-underline-offset:3px}del mark{text-decoration:line-through;text-decoration-thickness:2px}
.tag,.badge{display:inline-block;font-size:12px;line-height:1.6;padding:0 8px;border-radius:999px;white-space:nowrap}.badge{background:var(--main-pale);color:var(--link);font-weight:700}
.tag.added{background:var(--addl);color:#fff}.tag.removed{background:var(--dell);color:#fff}.tag.changed{background:var(--chgl);color:#1d1500}.tag.moved{background:var(--soft);color:var(--mute)}
@media (prefers-color-scheme:dark){.tag.added,.tag.removed{color:#10161a}}
.legend{list-style:none;display:flex;flex-wrap:wrap;gap:4px 18px;margin:0 0 10px;padding:0;font-size:14px;color:var(--mute);font-weight:700}.legend i{display:inline-block;width:14px;height:14px;border-radius:4px;margin-right:6px;vertical-align:-2px;border:2px solid}
i.mod,i.changed{background:var(--chg);border-color:var(--chgl)}i.new{background:var(--new);border-color:var(--newl)}i.gone,i.removed{background:var(--del);border-color:var(--dell)}i.added{background:var(--add);border-color:var(--addl)}i.none,i.same{background:var(--soft);border-color:var(--mute)}
.mapbox{background:var(--card);border-radius:22px;padding:14px 16px;box-shadow:0 8px 28px var(--shade)}.map{position:relative;height:380px;margin:0 -2px}.file{position:absolute;padding:2px}.pair{min-width:0;overflow-wrap:anywhere}.fname{height:22px;padding-right:8px;font-size:12px;color:var(--mute);display:flex;gap:8px;justify-content:space-between;white-space:nowrap;overflow:hidden}.fname span:first-child{overflow:hidden;text-overflow:ellipsis}
.cells{position:relative;height:calc(100% - 22px)}.cell{position:absolute;border:2px solid var(--card);border-radius:14px;padding:7px 11px;overflow:hidden;font-size:13px;line-height:1.45;text-decoration:none;display:block}
.cell b{display:block;font-size:15px;overflow-wrap:anywhere}.cell span{display:block}.cell .mark{font-weight:650}
.cell.mod{background:var(--chg);color:var(--chgt)}.cell.new{background:var(--new);color:var(--newt)}.cell.gone{background:var(--del);color:var(--delt)}.cell.none{background:var(--soft);color:var(--mute)}
a.cell:hover{outline:2px solid var(--ink);outline-offset:-3px}.cell.on{outline:3px solid var(--ink);outline-offset:-4px}a:focus-visible,.panel:focus-visible,summary:focus-visible{outline:3px solid var(--link);outline-offset:2px}
.detail{display:grid;grid-template-columns:250px minmax(0,1fr);gap:24px;margin:20px 0 64px}nav h3{margin-top:0}nav ol{list-style:none;margin:0;padding:0}.js nav{position:sticky;top:12px;align-self:start;max-height:calc(100vh - 24px);overflow:auto}
nav a{display:block;padding:8px 12px;border-radius:12px;color:inherit;text-decoration:none;font-size:14px;line-height:1.45;overflow-wrap:anywhere}nav small{display:block;color:var(--mute)}nav a:hover{background:var(--card)}nav a.on{background:var(--hub);color:#fff;font-weight:700}nav a.on small{color:inherit}
.panel{background:var(--card);border-radius:22px;padding:24px 26px 28px;box-shadow:0 8px 28px var(--shade);margin-bottom:24px;scroll-margin-top:12px}.panel:focus{outline:none}.panel h3{margin:0;font-size:21px;overflow-wrap:anywhere}.panel>.sub{margin:4px 0 12px;overflow-wrap:anywhere}.js .panel:not(.on){display:none}
.sig{line-height:2}.chips{list-style:none;display:flex;flex-wrap:wrap;gap:8px;margin:0;padding:0}.chips li{background:var(--soft);border-radius:999px;padding:3px 14px;font-size:14px;font-weight:700;font-variant-numeric:tabular-nums}
.cands{margin:0;padding-left:20px}
.views{display:flex;flex-wrap:wrap}.views>input{position:absolute;opacity:0;pointer-events:none}.views>label{order:0;border:1px solid var(--line);padding:4px 12px;font-size:13px;cursor:pointer;margin-right:-1px}
.views>label:first-of-type{border-radius:999px 0 0 999px}.views>label:last-of-type{border-radius:0 999px 999px 0}.views>input:checked+label{background:var(--hub);color:#fff;border-color:var(--hub)}.views>input:focus-visible+label{outline:3px solid var(--link);outline-offset:2px}
.view{order:1;flex:0 0 100%;min-width:0;overflow-x:auto;padding:18px 12px;margin-top:12px;background:var(--soft);border-radius:18px}.views>input~.view{display:none}.views>input:nth-of-type(1):checked~.view:nth-of-type(1),.views>input:nth-of-type(2):checked~.view:nth-of-type(2),.views>input:nth-of-type(3):checked~.view:nth-of-type(3){display:block}
.chart{display:block;margin:0 auto;max-width:none;fill:var(--ink)}.chart .n>rect,.chart .n>path{fill:var(--card);stroke:var(--mute);stroke-width:1.2}
.chart .added>rect,.chart .added>path{fill:var(--add);stroke:var(--addl);stroke-width:2}.chart .removed>rect,.chart .removed>path{fill:var(--del);stroke:var(--dell);stroke-width:2;stroke-dasharray:6 4}.chart .changed>rect,.chart .changed>path{fill:var(--chg);stroke:var(--chgl);stroke-width:2}
.chart .n.fold>rect{fill:none;stroke:var(--line);stroke-dasharray:4 4}.chart .n.cap>rect{fill:var(--main-pale);stroke:none}.chart .frame>rect{fill:none;stroke:var(--mute);stroke-width:1;stroke-dasharray:3 4}
.chart .code{font-family:var(--mono);font-size:12.5px}.chart .removed .code,.chart .old{text-decoration:line-through}.chart.single .removed .code{text-decoration:none}.chart .old{fill:var(--delt)}.chart .new{fill:var(--addt)}.chart .hit{font-weight:700}
.chart .tag{font-size:12px;font-weight:650}.chart .added .tag{fill:var(--addt)}.chart .removed .tag{fill:var(--delt)}.chart .changed .tag{fill:var(--chgt)}.chart .moved .tag,.chart .same .tag{fill:var(--mute);font-weight:400}
.chart .where,.chart .note{font-size:12px;fill:var(--mute)}.chart .label{font-size:12.5px;font-weight:650}.chart .label.added{fill:var(--addt)}.chart .label.removed{fill:var(--delt)}.chart .ending{font-size:12px;font-weight:650}
.chart .edge{fill:none;stroke:var(--mute);stroke-width:1.5}.chart .tip{fill:var(--mute)}.chart .edge.added{stroke:var(--addl);stroke-width:2}.chart .tip.added{fill:var(--addl)}.chart .edge.removed{stroke:var(--dell);stroke-width:2;stroke-dasharray:6 4}.chart .tip.removed{fill:var(--dell)}.chart .edge.aside{stroke-dasharray:2 4}
.access{width:auto;min-width:min(100%,520px)}.access th,.access td{padding:6px 16px 6px 0}.access tbody th{font:13px var(--mono);overflow-wrap:anywhere}.acc{display:inline-block;margin-right:6px;padding:0 7px;border-radius:3px;background:var(--soft);font-size:13px}.acc.added{background:var(--add);color:var(--addt);font-weight:650}.acc.removed{background:var(--del);color:var(--delt);font-weight:650}
details{margin:10px 0}summary{cursor:pointer}
@media (max-width:760px){.diffs{font-size:14px}.diffs th,.diffs td{padding:10px 8px}.summary div{padding:12px 14px}.summary dd{font-size:24px}.wrap{padding:0 14px}h1{font-size:27px}h2{font-size:22px}.story{padding:18px 16px}.detail{grid-template-columns:minmax(0,1fr)}.js nav{position:static;max-height:none}.panel{padding:16px 14px}.mapbox{overflow-x:auto}.map{min-width:820px}}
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
