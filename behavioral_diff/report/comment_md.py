"""PR コメントの本文。report は PR のコードが動いた後の成果物なので、文字列はすべて切ってからエスケープする。

題名と repo_url は使わない。run_url は呼び出し側が作る信頼できる値だけを渡す。
"""

from __future__ import annotations

import re

from . import outside, stories
from .behavior import groups, passed, when_text
from .declared import SAME_DISPLAY, inactive_text, signature_texts
from .flowchart import NOTICE_KINDS, TRUNCATED_NOTE, truncated_same
from .mermaid import MAX_CELLS, change_map, changes_flow, flow_chart
from .summary_md import comment_text as _text, empty_text, has_missing, outside_count, outside_text

MARKER = "<!-- behavioral-diff -->"
MAX_LENGTH = 60_000  # GitHub の上限は 65,536 文字
MAX_OPEN = 3
MAX_ROWS = 10
MAX_CAUSES = 10
MAX_VALUES = 5
MAX_LISTED = 30
MAX_LIST_LENGTH = 8_000
MAX_UNITS = 5
ONE_SIDED = (("added", "新規関数", "after"), ("removed", "削除した関数", "before"))
MAX_UNCHECKED = 20
MAX_UNCHECKED_TEXT = 120
MAX_UNCHECKED_LENGTH = 15_000
MAX_TARGETS = 20  # 1つの内容で載せる対象
MAX_CHARTS = 30  # 図を載せる関数の数
MAX_OPEN_CHARTS = 2
MAX_OPEN_CHART_LENGTH = 3_000  # これより長い図は折りたたむ
MAX_OPEN_FILES = 4  # 変更マップのファイルがこれより多ければ折りたたむ
MAX_CHARTS_LENGTH = 45_000
MIN_CHARTS_LENGTH = 10_000  # 動作差分の表が長くても、図に残す分
MAX_MAP_LENGTH = 10_000
CHART_TEXT = 8_000  # 図の節で、図以外の文が使う長さの上限
MAX_NOTES = 30  # シグネチャや無効な部分の一覧の行数
MAX_NOTES_LENGTH = 8_000
MAX_OPEN_SIGNATURES = 3
SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _say(text: str) -> str:
    return "".join(f"<code>{_text(t)}</code>" if i % 2 else _text(t) for i, t in enumerate(text.split("`")))


def _value(row) -> str:
    """条件の値を決める変更の1行。"""
    n = row.node
    texts = [n[side]["text"] for side in ("before", "after") if n[side]]
    return f"- {_text(row.function['short_name'])}: {' → '.join(f'<code>{_text(t)}</code>' for t in texts)}"


def _block(group) -> list:
    """1つの条件の見出しと表。"""
    out = [f"#### {_say(when_text(group.when)) if group.when else '条件によらず変わる動き'}", ""]
    out += [f"- きっかけ: {_text(r.function['short_name'])} で {_say(when_text(r.when))}、"
            f"{_say('、'.join(f'`{c}`' for c in passed(r)))} を渡すようになった" for r in group.causes[:MAX_CAUSES]]
    if len(group.causes) > MAX_CAUSES:
        out.append(f"- きっかけはほか{len(group.causes) - MAX_CAUSES}件")
    out += [""] if group.causes else []
    values = list(dict.fromkeys(map(_value, reversed(group.values))))
    if values:
        out += ["条件の値が決まるところ", "", *values[:MAX_VALUES]]
        if len(values) > MAX_VALUES:
            out.append(f"- ほか{len(values) - MAX_VALUES}件")
        out.append("")
    out += ["| どこで | 変更前 | 変更後 |", "|---|---|---|"]
    for row in group.rows[:MAX_ROWS]:
        cells = " | ".join("<br>".join(map(_say, side)) for side in (row.before, row.after))
        out.append(f"| {_text(row.function['short_name'])} | {cells} |")
    if len(group.rows) > MAX_ROWS:
        out += ["", f"ほか{len(group.rows) - MAX_ROWS}件"]
    return out + [""]


def _length(lines: list) -> int:
    return sum(len(line) + 1 for line in lines)


def _one_sided(function: dict) -> bool:
    return function["match"] in ("added", "removed")


def _behavior(functions: list, room: int) -> list:
    items = groups(functions)  # きっかけや条件の値は、新規の関数からもたどる
    for group in items:  # 新規と削除の行は条件を持たないので、条件のある組の行は残る
        group.rows = [r for r in group.rows if not _one_sided(r.function)]
    items = [g for g in items if g.rows]
    if not items:
        return ["表にまとめられる動きはありません。詳しいレポートを確認してください。", ""]
    room -= 600  # 見出し、折りたたみ、注記の分
    shown, folded, dropped, estimated = [], [], 0, False
    for group in items:
        block = _block(group)
        if _length(block) > room:  # 条件のまとまり単位で落とす
            dropped += 1
            continue
        room -= _length(block)
        (shown if len(shown) < MAX_OPEN else folded).append(block)
        estimated = estimated or bool(group.causes or group.values) or any(r.raw for r in group.rows)
    out = ["### 動作差分", ""] + [line for block in shown for line in block]
    if folded:
        out += ["<details>", f"<summary>ほかの条件 {len(folded)}件</summary>", ""]
        out += [line for block in folded for line in block]
        out += ["</details>", ""]
    if dropped:
        out += [f"長さの都合で、条件 {dropped}件を省略しています。詳しいレポートを確認してください。", ""]
    if estimated:
        out += ["条件ときっかけは、このPRで変わった代入や引数を、同じ名前でたどってまとめた推定です。", ""]
    return out


def _names(functions: list) -> str:
    names = "、".join(_text(f["short_name"], MAX_UNCHECKED_TEXT) for f in functions[:MAX_UNITS])
    return f"{len(functions)}関数（{names}{' など' if len(functions) > MAX_UNITS else ''}）"


def _capped(rows) -> tuple[list, int]:
    """行の数と長さを抑える。戻り値は (載せる行, 載せない行の数)。"""
    shown, used, rows = [], 0, list(rows)
    for row in rows[:MAX_NOTES]:
        if used + len(row) > MAX_NOTES_LENGTH:
            break
        used += len(row) + 1
        shown.append(row)
    return shown, len(rows) - len(shown)


def _signatures(functions: list) -> list:
    """宣言が変わった関数の表。"""
    rows = []
    for function in functions:
        texts = signature_texts(function)
        if function["match"] != "signature_changed" or not texts:
            continue
        old, new = texts
        cells = [_text(old), _text(new) if old != new else SAME_DISPLAY]
        if old != new and truncated_same(*cells):
            cells[1] += TRUNCATED_NOTE
        rows.append(f"| {_text(function['short_name'], MAX_UNCHECKED_TEXT)} | {' | '.join(cells)} |")
    if not rows:
        return []
    shown, hidden = _capped(rows)
    table = ["| 関数 | 変更前 | 変更後 |", "|---|---|---|", *shown, ""]
    if hidden:
        table += [f"ほか{hidden}件", ""]
    title = "宣言が変わった関数"
    if len(rows) <= MAX_OPEN_SIGNATURES:
        return [f"#### {title}", "", *table]
    return ["<details>", f"<summary>{title} {len(rows)}件</summary>", "", *table, "</details>", ""]


def _inactive_say(function: dict) -> str:
    """_say は <code> の後ろの空白を落とすので、この文では戻す。"""
    return _say(inactive_text(function)).replace("</code>など", "</code> など")


def _inactive_note(function: dict) -> str:
    return f"この図に出ていない変更: {_inactive_say(function)}" if inactive_text(function) else ""


def _inactive_list(functions: list) -> list:
    """図の下に書けなかった関数の、プリプロセッサの行や無効な部分の変更。"""
    rows = [f"- {_text(f['short_name'], MAX_UNCHECKED_TEXT)}: {_inactive_say(f)}"
            for f in functions if inactive_text(f)]
    if not rows:
        return []
    shown, hidden = _capped(rows)
    out = ["図に出ないプリプロセッサの行か、無効な部分の変更がある関数", "", *shown]
    if hidden:
        out += ["", f"ほか{hidden}件"]
    return out + [""]


def _summary(value, limit: int = MAX_UNCHECKED_TEXT) -> str:
    """<summary> の中は Markdown として解釈されないので、バックスラッシュのエスケープは外す。"""
    return re.sub(r"\\([\\*_\[\]~!])", r"\1", _text(value, limit))


def _block_lines(function: dict, parts: list, opened: bool) -> list:
    """関数1つの図。2枚目以降には、どの図のどの文の中かを添える。"""
    note = _inactive_note(function)
    body = [note, ""] if note else []
    for i, part in enumerate(parts):
        if i:
            body += [f"図{i + 1}: {_text(part.where)}", ""]
        body += [part.chart, ""]
    if opened:
        return [f"**{_text(function['short_name'], MAX_UNCHECKED_TEXT)}**", "", *body]
    count = f"（図{len(parts)}枚）" if len(parts) > 1 else ""
    return ["<details>", f"<summary>{_summary(function['short_name'])}{count}</summary>", "", *body, "</details>", ""]


def _charts(functions: list, room: int, drawn: dict) -> list:
    """関数ごとのフローチャート。描けなかった関数も名前を出す。drawn は描いた図の置き場。"""
    found, missing, large, still = [], [], [], []
    targets = [f for f in functions if not _one_sided(f)]
    for function in targets:
        if not changes_flow(function["flow"]):
            still.append(function)
            continue
        if id(function) not in drawn:  # report の id は信頼しない
            drawn[id(function)] = flow_chart(function["flow"])
        (large if drawn[id(function)] is None else found).append(function)
    if not targets:
        return []
    blocks: dict = {}  # id(function) -> (開いて見せるか, 行)
    for function in found:  # 最初に開いて見せるものは、レポートの順に決める
        parts = drawn[id(function)]
        if len(blocks) < MAX_OPEN_CHARTS and sum(len(p.chart) for p in parts) <= MAX_OPEN_CHART_LENGTH:
            block = _block_lines(function, parts, True)
            if _length(block) <= room:
                room -= _length(block)
                blocks[id(function)] = (True, block)
    # 残りは、多くの関数が載るように短い順に選ぶ
    rest = [(f, _block_lines(f, drawn[id(f)], False)) for f in found if id(f) not in blocks]
    for function, block in sorted(rest, key=lambda item: _length(item[1])):
        if len(blocks) < MAX_CHARTS and _length(block) <= room:
            room -= _length(block)
            blocks[id(function)] = (False, block)
    missing = [f for f in found if id(f) not in blocks]
    shown = [block for f in found for opened, block in [blocks.get(id(f), (None, None))] if opened]
    folded = [block for f in found for opened, block in [blocks.get(id(f), (None, None))] if opened is False]

    out = ["### 関数の詳細", ""]
    if blocks:
        out += ["緑は追加、赤の破線は削除、黄は変更です。変更のない処理は1つにまとめています。", ""]
    out += [line for block in shown for line in block]
    if folded:
        out += [f"{'ほかの関数' if shown else '関数'}のフローチャート {len(folded)}件", ""]
        out += [line for block in folded for line in block]
    if missing:
        out += [f"図の数や長さの都合で、{_names(missing)}のフローチャートは詳しいレポートにだけあります。", ""]
    if large:
        out += [f"図が大きいため、{_names(large)}のフローチャートは詳しいレポートにだけあります。", ""]
    if still:
        out += [f"{_names(still)}は、処理の流れに差がないため図がありません（宣言などの変更）。", ""]
    out += _inactive_list([f for f in targets if id(f) not in blocks])
    return out + _signatures(targets)


NO_MAP = ["長さの都合で、変更マップを省略しています。詳しいレポートを確認してください。", ""]


def _map(functions: list, room: int) -> list:
    """変更マップ。room に入らなければ、載せる関数を減らす。"""
    if len(functions) < 2:
        return []
    cells = MAX_CELLS
    chart, hidden = change_map(functions, cells)
    while len(chart) > min(MAX_MAP_LENGTH, room - 200):
        cells = min(cells, len(functions)) * 3 // 4
        if cells < 2:
            return NO_MAP
        chart, hidden = change_map(functions, cells)
    lines = [chart, ""] + ([f"ほか{hidden}関数", ""] if hidden else [])
    if chart.count("\nsubgraph ") > MAX_OPEN_FILES:
        lines = ["<details>", f"<summary>{len(functions)}関数をファイルごとに見る</summary>", "", *lines, "</details>", ""]
    return ["### 変更マップ", "", *lines]


def _listed(functions: list) -> list:
    """新規関数と削除した関数は、名前とパスだけを並べる。"""
    out: list = []
    for match, title, side in ONE_SIDED:
        found = [f for f in functions if f["match"] == match]
        if not found:
            continue
        rows: list = []
        used = 0
        for function in found[:MAX_LISTED]:
            path = (function.get(side) or {}).get("path", "")
            row = f"- {_text(function['short_name'], MAX_UNCHECKED_TEXT)}（{_text(path, MAX_UNCHECKED_TEXT)}）"
            row += f" — 図に出ない変更: {_inactive_say(function)}" if inactive_text(function) else ""
            if used + len(row) > MAX_LIST_LENGTH:
                break
            used += len(row) + 1
            rows.append(row)
        out += ["<details>", f"<summary>{title} {len(found)}件</summary>", "", *rows]
        if len(found) > len(rows):
            out += ["", f"ほか{len(found) - len(rows)}件"]
        out += ["", "</details>", ""]
    return out


def _unchanged_text(report: dict) -> str:
    """変更した関数がなく、新規か削除だけのとき。"""
    numbers = "、".join(f"{title} {count}件" for match, title, _ in ONE_SIDED
                        if (count := sum(f["match"] == match for f in report["functions"])))
    unclassified = int(report["summary"].get("unclassified", 0))
    also = outside_text(report)
    also = "。" + also if also else ""
    if unclassified:
        return f"表に出せる既存の関数の変更はありません（分類できない変更 {unclassified}関数があります）。{numbers}{also}"
    scope = "解析できた範囲では、" if has_missing(report) else ""
    return f"{scope}既存の関数に変更はありません。{numbers}{also}"


def _target(warning: dict) -> str:
    path, detail = (_text(warning.get(k) or "", MAX_UNCHECKED_TEXT) for k in ("path", "detail"))
    return f"{path}（{detail}）" if path and detail else path or detail


def _unchecked(warnings: list) -> list:
    """同じ内容の警告は1行にまとめる。長さが足りなければ、対象を減らして内容の行を残す。"""
    if not warnings:
        return []
    grouped: dict = {}  # message -> 警告。最初に出た順
    for warning in warnings:
        grouped.setdefault(warning["message"], []).append(warning)
    kinds: list = []  # [内容, 件数, 対象の候補, 載せる対象]
    used = 0
    for message, found in list(grouped.items())[:MAX_UNCHECKED]:
        name = _text(message, MAX_UNCHECKED_TEXT)
        used += len(f"| {name} | {len(found)} | ほか{len(found)}件 |") + 1
        if used > MAX_UNCHECKED_LENGTH:
            break
        targets = []
        for warning in found:
            if len(targets) == MAX_TARGETS + 1:  # 「ほか」の件数は、残りの警告の数から出す
                break
            target = _target(warning)
            if target:
                targets.append(target)
        total = sum(1 for w in found if w.get("path") or w.get("detail"))
        kinds.append((name, len(found), targets[:MAX_TARGETS], total, []))
    for index in range(MAX_TARGETS):  # 1件ずつ順に配り、余った長さはほかの内容に回る
        for _, _, targets, _, shown in kinds:
            if index < len(targets) and len(shown) == index and used + len(targets[index]) + 4 <= MAX_UNCHECKED_LENGTH:
                used += len(targets[index]) + 4
                shown.append(targets[index])
    rows = []
    for name, count, _, total, shown in kinds:
        rest = [f"ほか{total - len(shown)}件"] if total > len(shown) else []
        rows.append(f"| {name} | {count} | {'<br>'.join(shown + rest)} |")
    out = ["<details>", "<summary>未確認の範囲の一覧</summary>", "", "| 内容 | 件数 | 対象 |", "|---|---|---|", *rows]
    hidden = list(grouped.values())[len(kinds):]
    if hidden:
        out += ["", f"ほか{len(hidden)}種類 {sum(map(len, hidden))}件"]
    return out + ["", "</details>", ""]


def _footer(run_url: str, commits: str) -> list:
    return [f"[詳しいレポート（フローチャート・変更マップ）]({run_url})", "",
            f"コードは実行していません。{commits}"]


def _join(lines: list) -> str:
    text = "\n".join(lines) + "\n"
    return text.encode("utf-8", "replace").decode("utf-8")  # 対になっていないサロゲートは送れない


def _unchecked_warnings(report: dict) -> list:
    """未確認の範囲になる警告。"""
    return [w for w in report["warnings"] if w["kind"] not in NOTICE_KINDS | {"config_changed"}]


def _head(report: dict) -> list:
    """目印、件数、未確認の範囲と構成の変化。"""
    summary = report["summary"]
    count = {key: int(summary.get(key, 0)) for key in (
        "changed", "added", "removed", "unclassified", "units_ok", "units_total", "units_failed", "unsupported_files")}
    hidden = f" ｜ 分類できない変更 {count['unclassified']}関数" if count["unclassified"] else ""
    items = f" ｜ 関数の外の変更 {outside_count(report)}件" if outside_count(report) else ""

    head = [MARKER, "## Behavioral Diff", "",
            f"**変更した関数 {count['changed']} ｜ 新規関数 {count['added']} ｜ 削除した関数 {count['removed']}**"
            f"{hidden}{items} ｜ 解析できた単位 {count['units_ok']} / {count['units_total']}", ""]
    warnings = _unchecked_warnings(report)
    if has_missing(report):
        number = len(warnings) or count["units_failed"] + count["unsupported_files"]
        head += [f"> **未確認の範囲 {number}件。この範囲については、差分の有無を判断できません。**", ""]
    if any(w["kind"] == "config_changed" for w in report["warnings"]):
        units = list(dict.fromkeys(u for c in report.get("config_changes", []) for u in c["units"]))
        names = ", ".join(_text(u, MAX_UNCHECKED_TEXT) for u in units[:MAX_UNITS])
        more = " ほか" if len(units) > MAX_UNITS else ""
        affected = f"（影響する解析単位 {len(units)}件: {names}{more}）" if units else ""
        head += [f"コンパイル条件などの構成が変わりました{affected}", ""]
    for warning in [w for w in report["warnings"] if w["kind"] == "context_failed"][:1]:
        reason = _text(warning.get("detail") or warning.get("message"), MAX_UNCHECKED_TEXT)
        head += [f"変更の流れの図は作れませんでした（{reason}）", ""]
    return head


def _comparison(report: dict, run_url: str) -> list:
    comparison = report["comparison"]
    shas = [str(comparison.get(side, "")) for side in ("before", "after")]
    commits = f"比較: `{shas[0][:7]}` → `{shas[1][:7]}`" if all(map(SHA.fullmatch, shas)) else ""
    return _footer(run_url, commits)


def render_comment(report: dict, run_url: str) -> str:
    functions = report["functions"]
    head = _head(report)
    footer = _comparison(report, run_url)
    listed = _listed(functions)
    unchecked = _unchecked(_unchecked_warnings(report))
    fixed = _length(head + listed + unchecked + footer)
    items = outside.markdown(report, _text, min(outside.MAX_LENGTH, (MAX_LENGTH - fixed) // 3))
    story = None
    if not functions:
        body = [empty_text(report), ""]
    elif all(map(_one_sided, functions)):
        body = [_unchanged_text(report), ""]
    else:
        room = MAX_LENGTH - fixed - _length(items)
        room -= _length(NO_MAP)
        # 一覧は図の長さに数えないので、先に空けておく
        targets = [f for f in functions if not _one_sided(f)]
        notes = _length(_signatures(targets)) + (MAX_NOTES_LENGTH + 200 if _inactive_list(targets) else 0)
        room -= notes
        story = stories.render(report, room - MIN_CHARTS_LENGTH)
    if story:  # 流れの図は「変更マップ」の位置に置き、関数ごとのフローチャートと変更マップは出さない
        head += ["### 変更マップ", "", *story.lines]
        body = _inactive_list(targets) + _signatures(targets) + _behavior(functions, room - _length(story.lines))
    elif functions and not all(map(_one_sided, functions)):
        drawn: dict = {}
        few = _charts(functions, min(MIN_CHARTS_LENGTH, room // 2), drawn)
        table = _behavior(functions, room - _length(few) + notes)
        # 表に使わなかった分を図に回す。図の前後の文の分も空けておく
        spare = min(MAX_CHARTS_LENGTH, room - _length(table) - CHART_TEXT)
        body = (_charts(functions, spare, drawn) if spare > MIN_CHARTS_LENGTH else few) + table
    if not story:
        head += _map(functions, MAX_LENGTH - _length(head + body + items + listed + unchecked + footer))
    text = _join(head + body + items + listed + unchecked + footer)
    return text if len(text) <= MAX_LENGTH else render_too_large(report, run_url)


def render_too_large(report: dict, run_url: str) -> str:
    """描画しきれない大きさのとき。件数とリンクだけにする。"""
    return _join(_head(report) + ["**変更が大きすぎてコメントには表示できません。**", ""] + _comparison(report, run_url))


def render_notice(message: str, run_url: str, head_sha: str) -> str:
    """結果を出せないときの短いコメント。message は固定の文だけを渡す。"""
    commit = f"対象: `{head_sha[:7]}`" if SHA.fullmatch(head_sha) else ""
    return _join([MARKER, "## Behavioral Diff", "", f"**{message}**", "", f"[実行ログ]({run_url})", "", commit])
