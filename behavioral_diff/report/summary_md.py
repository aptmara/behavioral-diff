"""ジョブ要約用の summary.md。文字列は report 由来のものをすべてエスケープする。"""

from __future__ import annotations

import re
from pathlib import Path

from . import outside as items
from .behavior import groups, passed, when_text
from .declared import SAME_DISPLAY, inactive_text, signature_texts
from .flowchart import NOTICE_KINDS, TRUNCATED_NOTE, guard_note, truncated_same

MAX_ROWS = 200
MAX_CELL_CHANGES = 5
MAX_DETAILS = 5
MAX_FLOW_LINES = 80
MAX_OUTSIDE = 60_000
UNSUPPORTED = "現在は未対応"

_ENTITIES = {"&": "&amp;", "<": "&lt;", ">": "&gt;", "|": "&#124;", "`": "&#96;", "$": "&#36;",
             # GitHub の通知と参照リンクにならないよう、直後に幅のない空白を置く
             "@": "&#64;\u200b", "#": "&#35;\u200b"}
_OPS = {"added": "追加", "removed": "削除", "changed": "変更"}
_MARKS = {"same": " ", "added": "+", "removed": "-", "changed": "~"}
_MATCHES = {"added": "新規関数", "removed": "削除した関数", "signature_changed": "シグネチャ変更",
            "ambiguous": "対応が曖昧"}


def _one_line(value) -> str:
    return " ".join(str(value).split())


def escape(value) -> str:
    """表のセルや本文に置くための変換。"""
    result = []
    for char in _one_line(value):
        if char in _ENTITIES:
            result.append(_ENTITIES[char])
        elif char in "\\*_[]~!":
            result.append("\\" + char)
        else:
            result.append(char)
    return "".join(result).replace("://", "&#58;//")  # URL の自動リンクを防ぐ


def comment_text(value, limit: int = 300) -> str:
    """PR コメントに置く文字列。長さを切ってからエスケープする。"""
    text = " ".join(str(value).split())
    if len(text) > limit:
        text = text[:limit - 1] + "…"
    # www. の自動リンクと GH-番号 の参照も防ぐ。バックスラッシュや実体参照は <code> の中でも解釈される
    text = re.sub(r"(?i)(www)\.", r"\1&#46;", escape(text))
    return re.sub(r"(?i)(gh-)(?=\d)", "\\1\u200b", text)


def has_missing(report: dict) -> bool:
    """解析できていない範囲があるか。コンパイル条件の変更だけの警告は数えない。"""
    summary = report["summary"]
    return bool(summary["units_failed"] or summary["unsupported_files"]
                or any(w["kind"] not in NOTICE_KINDS | {"config_changed"} for w in report["warnings"]))


def outside_count(report: dict) -> int:
    """関数の外の変更の件数。古い report.json にはない。"""
    listed = sum(len(f.get("outside_changes") or []) + int(f.get("outside_omitted") or 0)
                 for f in report.get("files") or [])
    return max(int(report["summary"].get("outside_items", 0)), listed)


def outside_text(report: dict) -> str:
    """関数の変更がないという文に続ける、関数の外の変更の件数。"""
    count = outside_count(report)
    return f"関数の外の変更が {count}件あります。" if count else ""


def empty_text(report: dict) -> str:
    """関数の変化が1件もないときの文。"""
    outside = outside_text(report)
    if has_missing(report):
        return ("解析できた範囲で表示できる関数の変化はありません。欠落があるため、差分なしとは判断できません。"
                + outside)
    if outside:
        return f"解析した範囲では、関数の構造差分は 0件です。{outside}"
    if report["summary"]["units_total"]:
        return "解析した範囲の構造差分は 0件です。"
    return "解析対象の変更はありません（対象なし）。"


def _pre(value) -> str:
    return "".join(_ENTITIES.get(c, c) if c != "#" else c for c in _one_line(value))


def _change_text(change: dict) -> str:
    before, after = change.get("before"), change.get("after")
    if before and after:
        text = f"{escape(before['text'])} → {escape(after['text'])}"
        if truncated_same(before["text"], after["text"]):
            text += TRUNCATED_NOTE
    elif after:
        text = f"追加: {escape(after['text'])}"
    else:
        text = f"{escape(guard_note(change)) or '削除'}: {escape(before['text'])}"
    if change.get("descendants"):
        text += f"（内側の文 {int(change['descendants'])}件）"
    if change.get("context"):
        text += f"　［条件: {escape(' / '.join(change['context']))}］"
    return text


def _change_cell(function: dict) -> str:
    changes = function["changes"]
    lines = [_change_text(c) for c in changes[:MAX_CELL_CHANGES]]
    if len(changes) > MAX_CELL_CHANGES:
        lines.append(f"ほか {len(changes) - MAX_CELL_CHANGES}件")
    if function["match"] in _MATCHES:
        lines.insert(0, _MATCHES[function["match"]])
    signature = signature_texts(function)
    if signature:
        old, new = signature
        lines.insert(1 if function["match"] in _MATCHES else 0,
                     SAME_DISPLAY if old == new else f"{escape(old)} → {escape(new)}")
    if inactive_text(function):
        lines.append(f"図に出ない変更: {_say(inactive_text(function))}")
    return "<br>".join(lines) or "変更あり（式や文の内訳はありません）"


def _basis_cell(function: dict, adapter: dict) -> str:
    capabilities = adapter.get("capabilities", [])
    state = escape(adapter.get("labels", {}).get("state", "状態"))
    lines = ["静的差分のみ・未実行"]
    if "typed_comparisons" not in capabilities:
        lines.append(f"入力候補: {UNSUPPORTED}")
    else:
        candidates: dict = {}
        for change in function["changes"]:
            for name, values in change.get("candidates", {}).items():
                merged = candidates.setdefault(name, [])
                merged.extend(v for v in values if v not in merged)
        if candidates:
            text = "; ".join(f"{escape(n)} = {escape(', '.join(v))}" for n, v in candidates.items())
            lines.append(f"入力候補（未実行）: {text}")
    if "paths" not in capabilities:
        lines.append(f"経路: {UNSUPPORTED}")
    structure = function["structure"]
    branches = structure["branches"]
    if branches["before"] is not None and branches["after"] is not None and branches["before"] != branches["after"]:
        lines.append(f"分岐数 {branches['before']} → {branches['after']}")
    if "state_accesses" not in capabilities:
        lines.append(f"{state}の読み書き: {UNSUPPORTED}")
    else:
        for mode, verb in (("write", "書き込む"), ("read", "読み取る")):
            gained = sum(1 for a in structure["state_accesses"] if mode in a["after"] and mode not in a["before"])
            lost = sum(1 for a in structure["state_accesses"] if mode in a["before"] and mode not in a["after"])
            if function["before"] and function["after"]:
                if gained:
                    lines.append(f"{verb}{state} +{gained}")
                if lost:
                    lines.append(f"{verb}{state} −{lost}")
        if structure["unresolved_accesses"]:
            lines.append(f"未解決の読み書き {len(structure['unresolved_accesses'])}件")
    return "<br>".join(lines)


def _say(text: str) -> str:
    return "".join(f"<code>{_pre(t)}</code>" if i % 2 else escape(t) for i, t in enumerate(text.split("`")))


def _behavior_lines(functions: list) -> list:
    """「いつ・変更前・変更後」の表。"""
    out = []
    items = groups(functions)
    for g in items[:MAX_DETAILS]:
        out += ["", f"### {_say(when_text(g.when)) if g.when else '条件によらず変わる動き'}", ""]
        out += [f"- きっかけ: {escape(r.function['short_name'])} で {_say(when_text(r.when))}、{_say('、'.join(f'`{c}`' for c in passed(r)))} を渡すようになった" for r in g.causes]
        out += [""] if g.causes else []
        out += ["| どこで | 変更前 | 変更後 |", "|---|---|---|"]
        for r in g.rows[:MAX_ROWS]:
            cells = ("<br>".join(map(_say, side)).replace("|", "&#124;") for side in (r.before, r.after))
            out.append(f"| {escape(r.function['short_name'])} | {' | '.join(cells)} |")
        if len(g.rows) > MAX_ROWS:
            out += ["", f"ほか{len(g.rows) - MAX_ROWS}件"]
    if len(items) > MAX_DETAILS:
        out += ["", f"ほかの条件 {len(items) - MAX_DETAILS}件は index.html を参照してください。"]
    if any(r.raw for g in items for r in g.rows) or any(g.causes for g in items):
        out += ["", "条件ときっかけは、このPRで変わった代入や引数を、同じ名前でたどってまとめた推定です。"]
    return out + [""]


def _flow_lines(entries: list, depth: int, lines: list) -> None:
    for entry in entries:
        if len(lines) > MAX_FLOW_LINES:
            return
        indent = "  " * depth
        if entry["op"] == "fold":
            lines.append(f"  {indent}… 変更なし（{int(entry['count'])}件省略）")
            continue
        before, after = entry.get("before"), entry.get("after")
        text = _pre((after or before)["text"])
        if entry["op"] == "changed":
            text = f"{_pre(before['text'])} → {text}"
            if truncated_same(before["text"], after["text"]):
                text += TRUNCATED_NOTE
        label = {"then": "", "body": "", "else": "else: ", "case": "", "catch": "catch: ", "lambda": "lambda: "}
        note = "（移動）" if entry.get("moved") else ""
        if guard_note(entry):
            note += f"（{_pre(guard_note(entry))}）"
        lines.append(f"{_MARKS[entry['op']]} {indent}{label.get(entry.get('slot'), '')}{_pre(entry['kind'])}: {text}{note}")
        _flow_lines(entry.get("children", []), depth + 1, lines)


def render_summary(report: dict) -> str:
    summary = report["summary"]
    comparison = report["comparison"]
    functions = report["functions"]
    adapters = {a["name"]: a for a in report["adapters"]}
    missing = has_missing(report)
    unclassified = summary.get("unclassified", 0)
    hidden = f" ｜ 分類できない変更 {unclassified}関数" if unclassified else ""

    hidden_files = len({w.get("path") for w in report["warnings"] if w["kind"] == "outside_changed"})
    out = [f"## {escape(report['title'])}", "",
           f"**変更した関数 {summary['changed']} ｜ 新規関数 {summary['added']} ｜ "
           f"削除した関数 {summary['removed']}** ｜ 変更なし {summary['unchanged']}{hidden}", "",
           f"解析単位: 成功 {summary['units_ok']} / {summary['units_total']}（失敗 {summary['units_failed']}） ｜ "
           f"未対応言語 {summary['unsupported_files']}ファイル ｜ 関数の外の変更 {outside_count(report)}件 ｜ "
           f"関数外・無効部分の内訳のない変更 {hidden_files}ファイル", "",
           "> 静的解析によるコード構造の変化です。コードは実行していません（未実行）。"]
    if missing:
        lost = sum(w["kind"] not in NOTICE_KINDS for w in report["warnings"])
        out += ["", f"> **欠落があります（{lost}件の警告）。解析できていない範囲については、差分の有無を判断できません。**"]
    before = comparison.get("before_label") or str(comparison.get("before", ""))[:10]
    after = comparison.get("after_label") or str(comparison.get("after", ""))[:10]
    out += ["", f"比較: {escape(before)} → {escape(after)}", ""]

    if functions:
        out += _behavior_lines(functions)
        out += ["### 関数ごとの変更", "", "| 関数 | 変更前 → 変更後 | 根拠・未確認事項 |", "|---|---|---|"]
        for function in functions[:MAX_ROWS]:
            out.append(f"| {escape(function['short_name'])} | {_change_cell(function)} | "
                       f"{_basis_cell(function, adapters.get(function['adapter'], {}))} |")
        if len(functions) > MAX_ROWS:
            out += ["", f"ほか {len(functions) - MAX_ROWS}件の関数は report.json を参照してください。"]
    else:
        out.append(empty_text(report))
    out += ["", *items.markdown(report, comment_text, MAX_OUTSIDE)]

    for function in functions[:MAX_DETAILS]:
        if not function["flow"]:
            continue
        lines: list = []
        _flow_lines(function["flow"], 0, lines)
        if len(lines) > MAX_FLOW_LINES:
            lines = lines[:MAX_FLOW_LINES] + ["  …（以下省略）"]
        where = function["after"] or function["before"]
        out += ["", "<details>",
                f"<summary>{_pre(function['short_name'])}（{_pre(where['path'])}:{int(where['start'])}）</summary>",
                "", "<pre>", *lines, "</pre>", "</details>"]

    if report["warnings"]:
        out += ["", "### 警告", ""]
        for warning in report["warnings"][:MAX_ROWS]:
            path = f"{escape(warning['path'])}: " if warning.get("path") else ""
            detail = f"（{escape(warning['detail'])}）" if warning.get("detail") else ""
            out.append(f"- {path}{escape(warning['message'])}{detail}")
        if len(report["warnings"]) > MAX_ROWS:
            out.append(f"- ほか {len(report['warnings']) - MAX_ROWS}件")
    return "\n".join(out) + "\n"


class SummaryWriter:
    def write(self, report: dict, out_dir: Path) -> Path:
        path = Path(out_dir) / "summary.md"
        path.write_text(render_summary(report), encoding="utf-8")
        return path
