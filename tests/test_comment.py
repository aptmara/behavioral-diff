"""PR コメントの本文と投稿。GitHub の API はローカルの HTTP サーバーで代える。"""

from __future__ import annotations

import io
import json
import os
import random
import re
import time
import subprocess
import sys
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from behavioral_diff import comment
from behavioral_diff.core import facts, treediff
from behavioral_diff.core.context import Plan, units as split_units
from behavioral_diff.core.labels import short
from behavioral_diff.report import comment_md, flowchart, stories
from behavioral_diff.report.html import render as render_html
from behavioral_diff.report.summary_md import render_summary
from behavioral_diff.report import mermaid
from behavioral_diff.report.comment_md import MARKER, MAX_LENGTH, render_comment

REPO = Path(__file__).resolve().parents[1]
NAME = "owner/game"
HEAD = "a" * 40
BASE = "b" * 40
TOKEN = "secret-token"
RUN_URL = "https://github.com/owner/game/actions/runs/7"


# ---- レポートの組み立て


def node(text, op="added", kind="call", children=None, line=3):
    value = {"text": text, "line": line}
    return {"op": op, "kind": kind, "slot": "body", "before": None if op == "added" else value,
            "after": None if op == "removed" else value, "children": children or []}


def function(name="Judge", flow=None, match="same_signature"):
    where = {"path": "src/a.cpp", "start": 1, "end": 9}
    return {"id": name, "short_name": name, "match": match, "changes": [], "flow": flow or [node("Jump()")],
            "before": None if match == "added" else where, "after": None if match == "removed" else where}


def conditions(count, rows=1, text="x", call=""):
    return [function(flow=[{**node(f"{text} > {i}", "same", "condition"),
                            "children": [{**node(f"Do{i}_{j}({call})", kind="other"), "slot": "then"} for j in range(rows)]}])
            for i in range(count)]


def report(functions=None, warnings=(), **summary):
    functions = [function()] if functions is None else functions
    counts = dict.fromkeys(comment.COUNTS, 0) | {"changed": len(functions), "units_total": 2, "units_ok": 2} | summary
    return {"schema": 1, "title": "成果物の題名", "summary": counts, "functions": functions,
            "comparison": {"before": BASE, "after": HEAD, "repo_url": "https://evil.example"},
            "warnings": list(warnings)}


def warning(path="a.cpp", kind="unit_failed", detail="理由"):
    return {"kind": kind, "path": path, "message": "解析できませんでした", "detail": detail}


# ---- 本文


def test_folds_conditions_and_counts_rows():
    body = render_comment(report(conditions(5, rows=12)), RUN_URL)
    opened, folded = body.split("<summary>ほかの条件 2件</summary>")
    assert body.startswith(MARKER + "\n## Behavioral Diff\n")
    assert opened.count("#### ") == 3 and folded.count("#### ") == 2
    assert body.count("ほか2件") == 5 and "Do0\\_9" in body and "Do0\\_10" not in body
    assert "</summary>\n\n#### " in body and body.count("<details>") == body.count("</details>")
    assert f"]({RUN_URL})" in body and "コードは実行していません。比較: `bbbbbbb` → `aaaaaaa`" in body
    assert "成果物の題名" not in body and "evil.example" not in body
    assert not re.search("品質|複雑さ|共通処理", body)


@pytest.mark.parametrize("count, rows", [(400, 10), (12, 10)])
def test_stays_within_limit(count, rows):
    long = "@#|" * 60 if count == 12 else "value" * 20
    value = report(conditions(count, rows, long, long if count == 12 else ""), [warning("@" * 500, detail="#" * 500)] * 60)
    body = render_comment(value, RUN_URL)
    assert len(body) <= MAX_LENGTH
    dropped = re.search(r"条件 (\d+)件を省略", body)
    assert dropped and body.count("#### ") + int(dropped[1]) == count
    assert body.count("<details>") == body.count("</details>") and body.count("<code>") == body.count("</code>")
    assert "| 60 | " in body and re.search(r"<br>ほか\d+件 \|\n\n</details>", body) and body.rstrip().endswith("`aaaaaaa`")
    assert all(line.endswith("|") for line in body.splitlines() if line.startswith("|"))


def test_hostile_strings():
    evil = "@user #12 GH-3 --> </details> a|b\n<img src=x> http://x.example www.x.example [l](u) ![i](u) `q` $x$"
    value = report([function(evil, [{**node(evil, "same", "condition"), "children": [{**node(evil), "slot": "then"}]}])],
                   [warning(evil, detail=evil)])
    body = render_comment(value, RUN_URL).replace(MARKER, "").replace(f"]({RUN_URL})", "")
    assert len(charts(body)) == 1 and body.count("```") == 2  # 図の中は test_flowchart_text_cannot_leave_its_label で見る
    body = re.sub(r"```mermaid\n.*?\n```", "", body, flags=re.S)
    body = re.sub(r"&#\d+;", "", body)  # 実体参照の番号は参照リンクにならない
    for raw in ("@user", "#12", "GH-3", "-->", "<img", "http://", "www.x", "[l](", "![i](", "$x$", "a|b"):
        assert raw not in body, raw
    assert body.count("</details>") == body.count("<details>") == 1
    table = [line for line in body.splitlines() if line.startswith("| ")]
    assert table and all(line.count("|") == 4 for line in table)


@pytest.mark.parametrize("extra, warnings, expected", [
    ({"units_failed": 1}, [warning()], "差分なしとは判断できません"),
    ({}, [], "構造差分は 0件"),
    ({"units_total": 0, "units_ok": 0}, [], "対象なし"),
    ({}, [warning(kind="config_changed")], "構造差分は 0件"),
])
def test_empty_states(extra, warnings, expected):
    body = render_comment(report([], warnings, **extra), RUN_URL)
    assert expected in body
    assert ("未確認の範囲 1件" in body) == ("units_failed" in extra)
    assert "変更なし" not in body


def test_missing_is_shown_above_differences():
    body = render_comment(report(warnings=[warning()] * 25), RUN_URL)
    assert body.index("未確認の範囲 25件") < body.index("### 動作差分")
    assert "差分の有無を判断できません" in body and "ほか5件" in body


# ---- 図


def charts(body):
    return re.findall(r"```mermaid\n(.*?)\n```", body, re.S)


def one(flow):
    """1枚に収まる図の文字列。"""
    part, = mermaid.flow_chart(flow)
    return part.chart


def test_flowchart_folds_the_rest_and_marks_changes():
    guard = node("dead", kind="condition", children=[{**node("return", kind="exit"), "slot": "then"}])
    fold = {"op": "fold", "slot": "body", "count": 2}
    text, = charts(render_comment(report([function(flow=[fold, guard, node("Same()", "same"), fold])]), RUN_URL))
    lines = text.splitlines()
    assert lines[1] == "flowchart TD"
    assert 'n3{"#12304;追加#12305;<br>dead"}' in lines
    assert any(line.startswith('n4(["') and "return" in line and "この後の3件を通らない" in line for line in lines)
    assert 'n3 -->|"はい"| n4' in lines and 'n3 -->|"いいえ"| n5' in lines
    assert "変更なし#65288;3件#65289;" in text and "Same" not in text  # 変更のない処理は1つにまとまる
    assert "class n3,n4 added" in lines


def test_flowchart_connects_code_after_one_sided_exit():
    fold = {"op": "fold", "slot": "body", "count": 2}
    added = one([node("return", kind="exit"), fold])
    assert 'n2 -.->|"変更前は続く"| n3' in added
    removed = one([fold, node("return", "removed", "exit")])
    assert 'n3 -.->|"変更後は続く"| n4' in removed


def test_flowchart_does_not_continue_after_unchanged_exit():
    branch = node("k", "same", "condition", [{**node("New()"), "slot": "then"}, {**node("return", "same", "exit"), "slot": "then"}])
    text = one([branch, node("After()", "same")])
    assert "return" in text and not re.search(r"^n4 -", text, re.M)


def check_labels(text):
    assert text.count("```") == 2 and text.count("%%{") == 1
    for line in text.splitlines()[3:-1]:
        assert re.fullmatch(r'n\d+(\[|\{|\{\{|\(\[)"[^"`<>]*(<br>[^"`<>]*)*"(\]|\}|\}\}|\]\))|n\d+ -\.?->?>?(\|"[^"]*"\|)? n\d+'
                            r"|classDef .*|class [n\d,]+ \w+", line), line


def test_flowchart_text_cannot_leave_its_label():
    evil = '"]; click n1 "javascript:alert(1)"\n```\n%%{init: {}}%% </details> <img src=x> #35; | end\u2028x'
    flow = [node(evil, kind=kind) for kind in ("call", "condition", "loop", "switch", "case", "try", "exit")]
    flow.append({**node(evil, "changed"), "after": {"text": evil + "2", "line": 1}})
    parts = mermaid.flow_chart(flow)
    assert any("click n1 #34;" in part.chart for part in parts)
    for part in parts:
        check_labels(part.chart)
    name, _ = mermaid.change_map([function(evil)] * 2)
    assert name.count("```") == 2 and "<img" not in name


def falls(nodes):
    """1つの版の並びの下へ進むか。(進む, break で抜ける)。図とは別に計算する。"""
    leaves = False
    for n in nodes:
        kids = [falls([c for c in n["children"] if c["slot"] == slot]) for slot in ("body", "then", "else")]
        text = (n["after"] or n["before"])["text"]
        if n["kind"] == "exit" and text != "MACRO()":  # マクロは条件付きかもしれないので、進むものとする
            return False, leaves or text == "break"
        if n["kind"] == "condition":
            then, other = kids[1], kids[2]
            leaves = leaves or then[1] or other[1]
            if not then[0] and not other[0]:
                return False, leaves
        elif n["kind"] == "try":
            catches = [falls(c["children"]) for c in n["children"] if c["slot"] == "catch"]
            leaves = leaves or kids[0][1] or any(c[1] for c in catches)
            if not kids[0][0] and not any(c[0] for c in catches):
                return False, leaves
        elif n["kind"] == "switch":
            cases = [falls(c["children"]) for c in n["children"]]
            default = any((c["after"] or c["before"])["text"] == "default" for c in n["children"])
            if default and not cases[-1][0] and not any(c[1] for c in cases):
                return False, leaves
    return True, leaves


def random_flow(random, depth=0, within="same", slot="body", moves=True):
    out = []
    for _ in range(random.randint(1, 3)):
        op = within if within != "same" else random.choice(["same", "same", "added", "removed", "changed"])
        moved = moves and within in ("added", "removed") and random.random() < .3
        kind = random.choice(["call", "exit", "exit", "condition", "loop", "switch", "try"] if depth < 3 else ["call", "exit"])
        text = random.choice(["return", "throw 1", "goto end", "continue", "MACRO()"]
                             + ["break"] * (depth and not moved)) if kind == "exit" else "x"
        entry = {**node(text, "same" if moved else op, kind), "slot": slot, **({"moved": True} if moved else {})}
        inner = "same" if entry["op"] == "changed" else entry["op"]
        if moved:  # 移動した節の中は変更なし
            entry["children"] = [{**node("return", "same", "exit"), "slot": "then"}] if kind == "condition" else []
            entry["kind"] = kind if kind in ("condition", "exit") else "call"
        elif kind == "condition":
            entry["children"] = random_flow(random, depth + 1, inner, "then", moves) + (
                random_flow(random, depth + 1, inner, "else", moves) if random.random() < .5 else [])
        elif kind == "loop":
            entry["children"] = random_flow(random, depth + 1, inner, moves=moves)
        elif kind == "try":
            entry["children"] = random_flow(random, depth + 1, inner, moves=moves) + [
                {**node("catch", inner, "other", random_flow(random, depth + 1, inner, moves=False)), "slot": "catch"}]
        elif kind == "switch":  # 囲みの移動は条件・繰り返し・try だけ
            for text in ["case 1", "case 2", "default"][random.randint(0, 1):random.randint(2, 3)]:
                case = inner if inner != "same" else random.choice(["same", "added", "removed"])
                entry["children"].append({**node(text, case, "case", random_flow(random, depth + 1, case, moves=False)), "slot": "case"})
        if not moved and depth < 3 and entry["kind"] in ("call", "condition", "loop") and random.random() < .15:
            inside = random_flow(random, 3, inner, "lambda", moves=False)  # 深さ3は、呼び出しと終了だけ
            for n in inside:
                for side in ("before", "after"):
                    if n[side] and n[side]["text"] == "break":
                        n[side] = {**n[side], "text": "return"}
            entry["children"] = entry["children"] + inside
        out.append(entry)
    return out


def test_edges_agree_with_each_version(monkeypatch):
    monkeypatch.setattr(mermaid, "MAX_BOXES", 10_000)
    source = random.Random(7)
    seen = set()
    for _ in range(3_000):
        flow = random_flow(source)
        ends = mermaid._Chart().sequence(flow, [mermaid._Edge("n0")], 0)
        expected = {side for side in ("before", "after") if falls(flowchart.project(flow, side))[0]}
        assert mermaid._alive(ends) == expected, json.dumps(flow, ensure_ascii=False)
        seen.add(frozenset(expected))
    assert len(seen) == 4


FOLD = {"op": "fold", "slot": "body", "count": 3}


def links(flow):
    text = one(flow)
    text = re.sub(r"#(\d+);", lambda c: chr(int(c[1])), text)
    return [line for line in text.splitlines() if re.match(r"n\d+ -", line)]


def test_macro_exit_may_continue():
    assert links([node("RETURN_IF_FAILED(hr)", kind="exit"), FOLD])[1:] == ['n2 -->|"終了しなければ"| n3', "n3 --> n4"]
    text = one([node("x"), node("return_if(a)", "same", "exit"), FOLD])
    assert "ここで終了することがある" in text and "return_if" in text


def test_one_sided_exit_is_linked_from_its_own_box():
    sides = [{**node("return 1", kind="exit"), "slot": "then"}, {**node("return 2", "same", "exit"), "slot": "else"}]
    found = links([node("k", "same", "condition", sides), FOLD])
    assert 'n3 -.->|"変更前は続く"| n5' in found and not any(line.startswith("n4 ") for line in found)


def test_replaced_exit_does_not_reach_the_rest():
    for flow in ([node("return 1", "removed", "exit"), node("return 2", kind="exit"), FOLD],
                 [node("return 2", kind="exit"), node("return 1", "removed", "exit"), FOLD]):
        found = links(flow)
        assert found[-1] == 'n3 -.->|"通らない"| n4' and len(found) == 3


def test_switch_edges():
    first = {**node("case 1", "same", "case", [node("f()"), node("break", "same", "exit")]), "slot": "case"}
    default = {**node("default", "same", "case", [node("X()")]), "slot": "case"}
    found = links([node("k", "same", "switch", [first, default]), FOLD])
    assert "n5 --> n8" in found and "n7 --> n8" in found  # break と、最後の分岐先の終わり
    assert not any(line.startswith("n6 ") and line.endswith(" n8") for line in found) and "次の分岐先へ" not in str(found)


def test_invisible_characters_stay_visible():
    changed = {**node("a", "changed"), "before": {"text": "a\u202eb", "line": 1}, "after": {"text": "ab", "line": 1}}
    assert "U#43;202E" in one([changed])


def test_map_is_shrunk_or_noted():
    many = [{**function(f"Scene{i}::Update"), "after": {"path": f"src/game/scenes/some/folder/Scene{i}Update.cpp"}}
            for i in range(110)]
    body = render_comment(report(many), RUN_URL)
    assert "### 変更マップ" in body and re.search(r"ほか\d+関数", body)
    assert comment_md._map(many, 300) == comment_md.NO_MAP


def test_charts_leave_room_for_the_table():
    many = [function(f"F{i}", [{**node(f"k{i}_{j}", "same", "condition"), "children": [{**node(f"Do{i}_{j}()"), "slot": "then"}]}
                               for j in range(20)]) for i in range(12)]
    body = render_comment(report(many), RUN_URL)
    assert len(body) <= MAX_LENGTH and charts(body) and "件を省略" not in body


def test_functions_without_flow_change_are_named():
    body = render_comment(report([function(f"F{i}") for i in range(31)] + [function("Sig", [node("x", "same")])]), RUN_URL)
    assert "1関数（Sig）は、処理の流れに差がないため図がありません" in body
    assert "図の数や長さの都合で、1関数（F30）のフローチャートは詳しいレポートにだけあります" in body


def test_large_flowcharts_are_named_not_hidden():
    big = function("Big", [node(f"x{i}", kind="condition") for i in range(600)])
    many = [function(f"F{i}") for i in range(40)]
    body = render_comment(report([big, *many]), RUN_URL)
    assert len(charts(body)) == 30 + 1 and "ほかの関数のフローチャート 28件" in body  # 1は変更マップ
    assert "図が大きいため、1関数（Big）のフローチャートは詳しいレポートにだけあります" in body
    assert "図の数や長さの都合で、10関数（F30、F31、F32、F33、F34 など）" in body
    assert body.count("<details>") == body.count("</details>") == 28
    deep = node("x", kind="condition")
    for _ in range(3_000):
        deep = {**node("x", kind="condition", children=[deep])}
    assert mermaid.flow_chart([deep]) is None
    assert mermaid.flow_chart(big["flow"]) is None and mermaid.flow_chart([node("x", "same")]) == []


# ---- 図の分割


def boxes(text):
    """図の箱の (色, ラベル)。"""
    css = {name: c for names, c in re.findall(r"^class (\S+) (\w+)$", text, re.M) for name in names.split(",")}
    return [(css[name], label) for name, label in re.findall(r'^(n\d+)[\[({]+"(.*?)"[\])}]+$', text, re.M)]


def changed_boxes(parts):
    """変更した文の箱。切り出した図の代わりの箱は除く。"""
    return sorted(found for part in parts for found in boxes(part.chart)
                  if found[0] != "fold" and "に続く" not in found[1])


def then(text, children, op="same", slot="then"):
    return {**node(text, op, "condition"), "children": [{**c, "slot": slot} for c in children]}


def steps(prefix, count, op="added"):
    """1つにまとまらない文の並び。"""
    return [node(f"{prefix}{i}", op, "condition") for i in range(count)]


def test_small_function_stays_in_one_chart():
    part, = mermaid.flow_chart([then("a", steps("t", 27))])
    assert part.where == "" and len(boxes(part.chart)) == 30


def test_large_branch_goes_to_another_chart():
    first, second = mermaid.flow_chart([then("flag", steps("t", 20)), then("g", steps("u", 15), slot="else")])
    assert "変更あり#65288;変更した文 20件#65289;<br>図2に続く" in first.chart and "t0" not in first.chart
    assert 'n1(["図1の『flag』が「はい」のとき"])' in decoded([second])[0].replace("<br>", "")
    assert "図1に戻る" in second.chart and second.where == "図1の『flag』の「はい」の中"
    stub = [found for found in boxes(first.chart) if "図2に続く" in found[1]]
    assert stub[0][0] == "added"
    mixed = mermaid.flow_chart([then("flag", steps("t", 20) + steps("r", 3, "removed")), *steps("u", 15)])
    assert [css for css, label in boxes(mixed[0].chart) if "図2に続く" in label] == ["changed"]


def test_long_sequence_is_cut_in_the_middle():
    parts = mermaid.flow_chart(steps("s", 70))
    assert len(parts) == 3 and [part.where for part in parts[1:]] == ["図1の続き", "図2の続き"]
    assert "図2に続く" in parts[0].chart and "図1の続き" in parts[1].chart and "図2に戻る" in parts[2].chart
    assert len(changed_boxes(parts)) == 70 and all(len(boxes(part.chart)) <= 30 for part in parts)


def force_split(monkeypatch, width=400):
    for name, value in (("SPLIT_BOXES", 6), ("MIN_CHUNK", 1), ("MAX_PARTS", 10_000), ("MAX_BOXES", 10_000),
                        ("WIDTHS", (width,))):
        monkeypatch.setattr(mermaid, name, value)


def unsplit(monkeypatch):
    force_split(monkeypatch, float("inf"))
    monkeypatch.setattr(mermaid, "SPLIT_BOXES", 10_000)


def number(flow, count):
    """どの文か分かるように番号を付ける。default は分岐先の判定に使うので変えない。"""
    for n in flow:
        for side in ("before", "after"):
            if n.get(side) and n[side]["text"] != "default":
                n[side] = {**n[side], "text": f"{n[side]['text'].split()[0]} {count[0]}"}
        count[0] += 1
        number(n.get("children") or [], count)
    return flow


@pytest.mark.parametrize("width", [300, 700, float("inf")])
def test_every_change_is_drawn_once_after_splitting(monkeypatch, width):
    source = random.Random(11)
    split = 0
    for _ in range(600):
        flow = number(random_flow(source), [0])
        for _ in range(source.randint(0, 2)):
            flow = number([then("w", flow, source.choice(["same", "added"])), *random_flow(source)], [0])
        if not mermaid.changes_flow(flow):
            continue
        unsplit(monkeypatch)
        whole = mermaid.flow_chart(flow)
        force_split(monkeypatch, width)
        parts = mermaid.flow_chart(flow)
        message = json.dumps(flow, ensure_ascii=False)
        assert len(whole) == 1 and changed_boxes(parts) == changed_boxes(whole), message
        assert ("関数の終わり" in parts[0].chart) == ("関数の終わり" in whole[0].chart), message
        for i, part in enumerate(parts[1:], 2):
            assert sum(f"図{i}に続く" in p.chart for p in parts) == 1, message
            check_labels(part.chart)
        split += len(parts) > 1
    assert split > 200


@pytest.mark.parametrize("width", [300, float("inf")])
def test_edges_agree_with_each_version_after_splitting(monkeypatch, width):
    force_split(monkeypatch, width)
    source = random.Random(7)
    seen, split = set(), 0
    for _ in range(3_000):
        flow = random_flow(source)
        message = json.dumps(flow, ensure_ascii=False)
        plan = mermaid._Plan(width)
        plan.sequence(flow)
        chart = mermaid._Chart(plan.cuts)
        ends = chart.sequence(flow, [mermaid._Edge("n0")], 0)
        expected = {side for side in ("before", "after") if falls(flowchart.project(flow, side))[0]}
        assert mermaid._alive(ends) == expected, message
        assert mermaid._entering(ends) == mermaid._entering(mermaid._Chart().sequence(flow, [mermaid._Edge("n0")], 0)), message
        seen.add(frozenset(expected))
        split += len(chart.parts) > 1
    assert len(seen) == 4 and split > 500


def decoded(parts):
    return [re.sub(r"#(\d+);", lambda c: chr(int(c[1])), part.chart) for part in parts]


def test_cut_branch_that_ends_in_one_version(monkeypatch):
    force_split(monkeypatch, float("inf"))
    # 追加した終了だけの枝は、変更前だけが抜ける
    first, second, *_ = decoded(mermaid.flow_chart([then("k", [*steps("a", 8), node("return 1", kind="exit")]), FOLD]))
    assert re.search(r'-->\|"はい"\| n\d+', first) and "■ この中で終了" not in first
    assert re.search(r'-\.->\|"変更前は続く"\| n\d+', first) and "図1に戻る" in second


def test_cut_branch_that_ends_in_both_versions(monkeypatch):
    force_split(monkeypatch, float("inf"))
    flow = [then("k", [*steps("a", 8), node("return 1", "same", "exit")]), FOLD]
    parts = decoded(mermaid.flow_chart(flow))
    stub = re.search(r'^(n\d+)\["変更あり.*図2に続く<br>■ この中で終了"\]$', parts[0], re.M)[1]
    assert not re.search(rf"^{stub} -", parts[0], re.M)  # 枝からは、後の処理へ進まない
    assert not any("に戻る" in part for part in parts[1:])


def test_break_leaves_the_cut_chart(monkeypatch):
    force_split(monkeypatch, float("inf"))
    body = [then("k", [*steps("a", 8), node("break", "same", "exit")]), node("z()")]
    loop = {**node("i", "same", "loop"), "children": body}
    first, second, third, *_ = decoded(mermaid.flow_chart([loop, FOLD]))
    assert "繰り返し（分岐）を抜ける" in second and "途中で抜ける場合" in first and "図1に戻る" in second
    assert "繰り返し（分岐）を抜ける" in third and "図2に戻る" not in third  # 枝は break だけで終わる
    stub = re.search(r'^(n\d+)\[.*図2に続く', first, re.M)[1]
    fold = re.search(r'^(n\d+)\["変更なし（3件）', first, re.M)[1]
    assert f'{stub} -->|"途中で抜ける場合"| {fold}' in first


def exit_node(text, op="same"):
    return node(text, op, "exit")


def loop_of(children, op="same"):
    return {**node("i", op, "loop"), "children": children}


def stubs(flow):
    """切り出した図の代わりの箱のラベル。図の順。"""
    return [label for text in decoded(mermaid.flow_chart(flow)) for _, label in boxes(text) if "に続く" in label]


@pytest.mark.parametrize("wrap, ending, expected", [
    ("loop", "continue", "■ 次の繰り返しへ"),
    ("try", "throw E()", "■ 例外を投げる"),
    ("", "throw E()", "■ この中で終了"),
    ("", "goto done", "■ 指定の場所へ移る"),
    ("", "co_return", "■ この中で終了"),
])
def test_cut_box_names_how_it_leaves(monkeypatch, wrap, ending, expected):
    force_split(monkeypatch, float("inf"))
    flow = [then("k", [*steps("a", 3), exit_node(ending)]), FOLD]
    if wrap == "loop":
        flow = [loop_of(flow)]
    elif wrap == "try":
        flow = [{**node("try", "same", "try"), "children": flow
                 + [{**node("catch", "same", "other", [node("log()")]), "slot": "catch"}]}]
    found = [label for label in stubs(flow) if "■" in label]
    assert found and all(label.endswith(f"<br>{expected}") for label in found)


def test_cut_box_with_several_ways_out(monkeypatch):
    force_split(monkeypatch, float("inf"))
    branch = then("m", [*steps("a", 3), exit_node("return 1")])
    branch["children"] += [{**exit_node("continue"), "slot": "else"}]
    assert stubs([loop_of([then("k", [branch]), FOLD])])[0].endswith("■ この後の処理へは進まない")


def test_cut_box_in_unreachable_code_says_nothing(monkeypatch):
    force_split(monkeypatch, float("inf"))
    found = stubs([exit_node("return"), then("k", [*steps("a", 3), exit_node("return 1")]), FOLD])
    assert found and "■" not in found[0]


@pytest.mark.parametrize("op, expected", [("added", "変更後は途中で抜ける"), ("removed", "変更前は途中で抜ける")])
def test_break_in_one_version_is_dotted(monkeypatch, op, expected):
    force_split(monkeypatch, float("inf"))
    body = [then("k", [*steps("a", 3, "changed"), exit_node("break", op)]), node("z()", "same")]
    first = decoded(mermaid.flow_chart([loop_of(body), FOLD]))[0]
    assert f'-.->|"{expected}"|' in first


def test_case_that_always_breaks(monkeypatch):
    force_split(monkeypatch, float("inf"))
    case = {**node("case 1", "same", "case", [*steps("a", 3), exit_node("break")]), "slot": "case"}
    text = "".join(decoded(mermaid.flow_chart([{**node("s", "same", "switch"), "children": [case]}, FOLD])))
    assert '"繰り返し・分岐を抜ける"|' in text and "途中で抜ける場合" not in text


def test_moved_statements_are_not_counted_as_changed(monkeypatch):
    force_split(monkeypatch, float("inf"))
    moved = [{**node(f"m{i}", "same", "condition"), "moved": True} for i in range(3)]
    assert stubs([then("k", moved, "added"), FOLD])[0].startswith("変更あり（囲みが変わった既存の処理 3件）<br>")
    assert stubs([then("k", [*moved, *steps("a", 2)], "added"), FOLD])[0].startswith(
        "変更あり（変更した文 2件、<br>囲みが変わった既存の処理 3件）<br>")


def exit_ways(nodes, caught):
    """1つの版の並びの (下へ進むか, 届く終了の抜け方)。図とは別に計算する。"""
    found = set()
    for n in nodes:
        text = (n["after"] or n["before"])["text"].split()[0]
        kids = {slot: [c for c in n["children"] if c["slot"] == slot] for slot in ("body", "then", "else", "catch")}
        if n["kind"] == "exit" and text != "MACRO()":
            way = {"break": "break", "continue": "continue", "goto": "goto"}.get(text)
            return False, found | {way or ("throw" if text == "throw" and caught else "function")}
        if n["kind"] == "condition":
            paths = [exit_ways(kids["then"], caught), exit_ways(kids["else"], caught)]
            found |= paths[0][1] | paths[1][1]
        elif n["kind"] == "loop":
            found |= exit_ways(kids["body"], caught)[1] - {"break", "continue"}
            continue
        elif n["kind"] == "try":
            paths = [exit_ways(kids["body"], True)]
            found |= paths[0][1] - {"throw"}
            paths += [exit_ways(c["children"], caught) for c in kids["catch"]]
            found |= set().union(*(ways for _, ways in paths[1:]))
        elif n["kind"] == "switch":
            cases = [exit_ways([c for c in case["children"] if c["slot"] != "lambda"], caught) for case in n["children"]]
            found |= set().union(*(ways for _, ways in cases)) - {"break"}
            if any((c["after"] or c["before"])["text"] == "default" for c in n["children"]) and not cases[-1][0] \
                    and not any("break" in ways for _, ways in cases):
                return False, found
            continue
        elif kids["body"]:  # catch
            paths = [exit_ways(kids["body"], caught)]
            found |= paths[0][1]
        else:
            continue
        if not any(falls_through for falls_through, _ in paths):
            return False, found
    return True, found


def in_try(nodes, target, sides=frozenset()):
    """target が try の中にある版。見つからなければ None。"""
    for n in nodes:
        if n is target:
            return sides
        for child in n["children"]:
            inner = sides
            if child["slot"] == "lambda":
                inner = mermaid.BOTH
            elif n["kind"] == "try" and child["slot"] != "catch":
                inner = sides | mermaid._versions(n)
            found = in_try([child], target, inner)
            if found is not None:
                return found
    return None


def test_cut_box_text_agrees_with_how_each_version_leaves(monkeypatch):
    force_split(monkeypatch, float("inf"))
    original, seen = mermaid._Chart.cut, []
    flow: list = []

    def cut(chart, n, tail, into, draw):
        ends = original(chart, n, tail, into, draw)
        text = re.sub(r"#(\d+);", lambda c: chr(int(c[1])), "\n".join(chart.lines))
        label = [label for label in re.findall(r'^n\d+\["(.*)"\]$', text, re.M) if "に続く" in label][-1]
        if "■" in label:
            ways = set()
            for side in mermaid._entering(into):
                caught = side in in_try(flow, n)
                if n["kind"] == "case":  # 分岐先の並びは、どれからも始まる
                    for case in flowchart.project(tail, side):
                        ways |= exit_ways([c for c in case["children"] if c["slot"] != "lambda"], caught)[1]
                else:
                    ways |= exit_ways(flowchart.project(tail, side), caught)[1]
            ways -= {"break"}
            expected = mermaid.WAY_TEXT[ways.pop()] if len(ways) == 1 else mermaid.NO_WAY_TEXT
            assert label.endswith(f"■ {expected}"), json.dumps(flow, ensure_ascii=False)
            seen.append(expected)
        return ends

    monkeypatch.setattr(mermaid._Chart, "cut", cut)
    source = random.Random(5)
    for _ in range(3_000):
        flow[:] = random_flow(source)
        plan = mermaid._Plan(float("inf"))  # flow_chart は節を写すので、直接描く
        plan.sequence(flow)
        mermaid._Chart(plan.cuts).sequence(flow, [mermaid._Edge("n0")], 0)
    assert set(seen) == {*mermaid.WAY_TEXT.values(), mermaid.NO_WAY_TEXT}, set(seen)


def test_too_many_boxes_are_given_up_without_planning(monkeypatch):
    def fail(*args):
        raise AssertionError("計画しない")

    monkeypatch.setattr(mermaid, "_Plan", fail)
    assert mermaid.flow_chart([node(f"x{i}", kind="condition") for i in range(721)]) is None
    nested = [then(f"c{i}", steps("t", 9)) for i in range(80)]
    assert mermaid.flow_chart(nested) is None


def test_mergeable_statements_count_as_one_box():
    flow = [then("k", [node(f"x{i}", kind="other") for i in range(1_500)])]
    assert mermaid._least_boxes(flow) == 2 and len(mermaid.flow_chart(flow)) == 1


def test_wider_limits_are_not_tried_when_width_did_not_matter(monkeypatch):
    calls = []
    original = mermaid._draw
    monkeypatch.setattr(mermaid, "_draw", lambda nodes, plan: calls.append(plan) or original(nodes, plan))
    assert mermaid.flow_chart([node(f"x{i}", kind="condition") for i in range(600)]) is None
    assert len(calls) == 1


def test_long_sequence_is_measured_once_per_box(monkeypatch):
    measured = []
    original = mermaid._Item.measure
    monkeypatch.setattr(mermaid._Item, "measure", lambda item: measured.append(1) or original(item))
    mermaid.flow_chart(steps("s", 300))
    assert len(measured) == 300


def test_cut_heading_and_label_escape_hostile_text():
    evil = "@user #12 </details> <img src=x> `q` a|b\n```"
    value = function(evil, [then(evil, steps("t", 40))])
    parts = mermaid.flow_chart(value["flow"])
    for part in parts:
        check_labels(part.chart)
    body = render_comment(report([value]), RUN_URL)
    shown = re.sub(r"&#\d+;", "", re.sub(r"```mermaid\n.*?\n```", "", body, flags=re.S)).replace(MARKER, "")
    assert len(parts) > 1 and "図2: 図1の" in body
    for raw in ("@user", "#12", "<img", "```", "a|b"):
        assert raw not in shown, raw
    assert body.count("<details>") == body.count("</details>")


def test_folded_functions_have_their_own_details():
    split = function("A::big_one", [then("flag", steps("t", 40))])
    body = render_comment(report([function("F0"), function("F1"), function("x_y"), split]), RUN_URL)
    assert "ほかの関数のフローチャート 2件\n\n<details>\n<summary>x_y</summary>\n\n```mermaid" in body
    count = len(mermaid.flow_chart(split["flow"]))
    assert f"<summary>A::big_one（図{count}枚）</summary>" in body and body.count("<details>") == 2


def test_short_charts_are_chosen_first_and_keep_report_order(monkeypatch):
    monkeypatch.setattr(comment_md, "MAX_OPEN_CHARTS", 0)
    sizes = [20, 1, 25, 2, 1]
    functions = [function(f"Fn{i}", steps(f"s{i}_", size)) for i, size in enumerate(sizes)]
    lines = comment_md._charts(functions, 3_000, {})
    text = "\n".join(lines)
    assert re.findall(r"(?:\*\*|<summary>)(Fn\d)", text) == ["Fn1", "Fn3", "Fn4"]
    assert "図の数や長さの都合で、2関数（Fn0、Fn2）" in text and len(text) < 3_000 + 1_000


def test_underscore_between_letters_is_not_encoded():
    assert mermaid._safe("a_b_c") == "a_b_c"
    assert mermaid._safe("__FILE__") == "#95;#95;FILE#95;#95;"
    assert mermaid._safe("_x_") == "#95;x#95;"
    assert mermaid._safe("a__b") == "a#95;#95;b"


def test_change_map_groups_by_file_and_puts_all_kinds():
    value = [function(f"New{i}", match="added") for i in range(10)] + [function("Old", match="removed"), function("Fix")]
    text, hidden = mermaid.change_map(value)
    assert text.count("subgraph ") == 1 and hidden == 0
    assert "変更 1" in text and "新規 10" in text and "削除 1" in text and "ほか2件" in text
    assert mermaid.change_map(value * 20)[1] == 120 and "Fix" in mermaid.change_map(value * 20)[0]


# ---- 投稿


def archive(value, name="report.json", method=zipfile.ZIP_DEFLATED):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", method) as z:
        z.writestr(name, value if isinstance(value, (str, bytes)) else json.dumps(value))
    return out.getvalue()


class Fake:
    """API と成果物の置き場の代わり。"""

    def __init__(self):
        self.pull = {"number": 5, "state": "open", "head": {"sha": HEAD, "repo": {"id": 2}},
                     "base": {"repo": {"full_name": NAME}}}
        self.pulls = None
        self.comments: list = []
        self.zip = archive(report())
        self.artifacts = [{"id": 9, "name": "behavioral-diff", "expired": False}]
        self.writes, self.requests, self.errors = [], [], {}
        self.current = None  # 投稿直前の head

    def respond(self, method, path, query, headers, data):
        self.requests.append((method, path, query, headers.get("Authorization")))
        if self.errors.get(method, []) and path != "/blob":
            return self.errors[method].pop(0)
        page = int(query.get("page", ["1"])[0])
        root = f"/repos/{NAME}"
        if path == "/blob":
            return 200, {}, self.zip
        if path == f"{root}/pulls":
            return 200, {}, self.pulls or [self.pull]
        if path in (f"{root}/pulls/5", f"{root}/pulls/6"):
            return 200, {}, self.current or self.pull
        if path == f"{root}/actions/runs/7/artifacts":
            return 200, {}, {"artifacts": self.artifacts}
        if path == f"{root}/actions/artifacts/9/zip":
            return 302, {"Location": self.blob}, b""
        if method == "GET" and path in (f"{root}/issues/5/comments", f"{root}/issues/6/comments"):
            return 200, {}, self.comments[(page - 1) * 100:page * 100]
        if method in ("POST", "PATCH"):
            self.writes.append((method, path, data["body"]))
            return 201, {}, {}
        return 404, {}, {}


def own(body, number=1, login=comment.BOT, kind="Bot"):
    return {"id": number, "body": body, "user": {"login": login, "type": kind}}


@pytest.fixture
def fake(tmp_path, monkeypatch):
    state = Fake()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def handle_any(self):
            url = urlsplit(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(length)) if length else None
            status, headers, body = state.respond(self.command, url.path, parse_qs(url.query), self.headers, data)
            body = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            for name, value in {**headers, "Content-Length": str(len(body))}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_PATCH = handle_any

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    state.blob = f"http://127.0.0.1:{port}/blob"
    state.run = {"id": 7, "event": "pull_request", "conclusion": "success", "head_sha": HEAD, "head_branch": "topic",
                 "head_repository": {"id": 2, "owner": {"login": "forker"}}}
    state.waits = []
    monkeypatch.setattr(comment, "_sleep", state.waits.append)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")

    def run(event_body=None, **env):
        event = tmp_path / "event.json"
        event.write_text(json.dumps(event_body or {"workflow_run": state.run}), encoding="utf-8")
        return comment.main({"GITHUB_EVENT_PATH": str(event), "GITHUB_TOKEN": TOKEN, "GITHUB_REPOSITORY": NAME,
                             "GITHUB_API_URL": f"http://127.0.0.1:{port}", **env})

    state.main = run
    yield state
    server.shutdown()
    server.server_close()


def test_posts_for_fork_without_leaking_token(fake, capsys):
    assert fake.main() == 0
    ((method, path, body),) = fake.writes
    assert (method, path) == ("POST", f"/repos/{NAME}/issues/5/comments")
    assert body.startswith(MARKER) and "Judge" in body and RUN_URL in body
    pulls = next(q for _, p, q, _ in fake.requests if p.endswith("/pulls"))
    assert pulls["head"] == ["forker:topic"] and pulls["state"] == ["open"]
    auth = {p: a for _, p, _, a in fake.requests}
    assert auth["/blob"] is None and auth[f"/repos/{NAME}/actions/artifacts/9/zip"] == f"Bearer {TOKEN}"
    assert TOKEN not in "".join(capsys.readouterr()) + body


def same_run(fake, result="success", source=NAME):
    """解析と同じ実行の中のジョブとして動かす。"""
    head = {"sha": HEAD, "repo": source and {"id": 1, "full_name": source}}
    return fake.main({"pull_request": {"number": 5, "head": head}}, GITHUB_EVENT_NAME="pull_request",
                     GITHUB_RUN_ID="7", BEHAVIORAL_DIFF_RESULT=result)


@pytest.mark.parametrize("result", ["success", "failure"])
def test_posts_from_a_job_in_the_same_run(fake, result):
    assert same_run(fake, result) == 0
    ((method, path, body),) = fake.writes
    assert (method, path) == ("POST", f"/repos/{NAME}/issues/5/comments") and "Judge" in body and RUN_URL in body
    assert not any(p.endswith("/pulls") for _, p, _, _ in fake.requests)


def test_same_run_without_a_result_replaces_the_old_comment(fake):
    fake.comments = [own(MARKER + " 前の成功", 8)]
    assert same_run(fake, "cancelled") == 0 and comment.NO_RESULT in fake.writes[0][2]
    fake.writes, fake.artifacts = [], []
    assert same_run(fake, "failure") == 0 and comment.NO_RESULT in fake.writes[0][2]


@pytest.mark.parametrize("result, source", [("skipped", NAME), ("success", "forker/repo"), ("success", None)])
def test_same_run_does_nothing_for_forks(fake, result, source, capsys):
    assert same_run(fake, result, source) == 0
    assert fake.requests == [] and "何もしません" in capsys.readouterr().err


def test_updates_own_last_comment_only(fake):
    fake.comments = [own("x", n) for n in range(100)] + [
        own(MARKER + " 古い", 200), own(MARKER + " 古い", 201),
        own(MARKER, 300, "someone", "User"), own("引用 " + MARKER, 301)]
    assert fake.main() == 0
    ((method, path, body),) = fake.writes
    assert (method, path) == ("PATCH", f"/repos/{NAME}/issues/comments/201")
    fake.comments, fake.writes = [own(body, 201)], []
    assert fake.main() == 0 and fake.writes == []


def test_does_not_overwrite_others(fake):
    fake.comments = [own(MARKER, 1, "someone", "User"), own(MARKER, 2, comment.BOT, "User")]
    assert fake.main() == 0 and [w[0] for w in fake.writes] == ["POST"]


@pytest.mark.parametrize("change", [{"sha": "c" * 40}, {"repo": {"id": 3}}, {"repo": None}])
def test_ignores_other_pulls(fake, change):
    fake.pull["head"].update(change)
    assert fake.main() == 0 and fake.writes == []


def test_head_changed_before_posting(fake):
    fake.current = {"state": "open", "head": {"sha": "c" * 40}}
    assert fake.main() == 0 and fake.writes == []


@pytest.mark.parametrize("change", [{"event": "push"}, {"conclusion": "skipped"}, {"conclusion": "action_required"},
                                    {"conclusion": "neutral"}, {"conclusion": "stale"}, {"head_repository": None}])
def test_does_nothing(fake, change, capsys):
    fake.run.update(change)
    assert fake.main() == 0 and fake.requests == [] and "何もしません" in capsys.readouterr().err


def broken(value):
    value["functions"][0]["flow"][0]["after"] = {"text": "秘密の内容", "line": "x"}
    return value


@pytest.mark.parametrize("data", [
    archive("{ 秘密の内容"), archive(broken(report())), archive({**report(), "comparison": {"after": "c" * 40}}),
    archive(report([function("秘密の内容")], changed="秘密の内容")), b"not a zip",
    archive(report(), method=zipfile.ZIP_BZIP2), archive("[" * 100_000),
], ids=["json", "type", "sha", "count", "zip", "bzip2", "deep"])
def test_unreadable_result(fake, data, capsys):
    fake.zip = data
    assert fake.main() == 0
    ((_, _, body),) = fake.writes
    assert comment.UNREADABLE in body and "秘密の内容" not in body + capsys.readouterr().err


@pytest.mark.parametrize("limit", ["MAX_ZIP", "MAX_JSON"])
def test_too_large(fake, monkeypatch, limit):
    fake.zip = archive(json.dumps(report()) + " " * 100_000)
    monkeypatch.setattr(comment, limit, 100)
    assert fake.main() == 0 and comment.UNREADABLE in fake.writes[0][2]


@pytest.mark.parametrize("case", ["no_artifact", "expired", "other_name", "no_report"])
def test_no_result_replaces_old_comment(fake, case):
    fake.run["conclusion"] = "failure"
    fake.comments = [own(MARKER + " 前の成功", 8)]
    if case == "no_artifact":
        fake.artifacts = []
    elif case == "no_report":
        fake.zip = archive("x", "summary.md")
    else:
        fake.artifacts[0].update({"expired": True} if case == "expired" else {"name": "other"})
    assert fake.main() == 0
    ((method, _, body),) = fake.writes
    assert method == "PATCH" and comment.NO_RESULT in body and RUN_URL in body


def test_retries(fake):
    fake.errors = {"GET": [(502, {}, {}), (429, {"Retry-After": "7"}, {})], "POST": [(500, {}, {})]}
    assert fake.main() == 0 and len(fake.writes) == 1 and 7 in fake.waits
    posts = [i for i, r in enumerate(fake.requests) if r[0] == "POST"]
    between = fake.requests[posts[0] + 1:posts[1]]
    assert any(p.endswith("/issues/5/comments") for _, p, _, _ in between)  # 投稿の前に一覧を取り直す


@pytest.mark.parametrize("headers, expected", [({}, "pull-requests: write と actions: read"),
                                               ({"x-ratelimit-remaining": "0"}, "回数制限")])
def test_forbidden(fake, headers, expected, capsys):
    fake.errors = {"POST": [(403, headers, {})] * comment.ATTEMPTS}
    assert fake.main() == 1 and fake.writes == []
    err = capsys.readouterr().err
    assert expected in err and TOKEN not in err and "topic" not in err


def test_token_is_not_logged_on_unexpected_error(fake, capsys):
    assert fake.main(GITHUB_TOKEN="secret\nvalue") == 1
    assert "secret" not in capsys.readouterr().err


def test_imports_only_standard_library():
    code = ("import sys; before = set(sys.modules); sys.path.insert(0, sys.argv[1]); import behavioral_diff.comment\n"
            "new = {m.split('.')[0] for m in set(sys.modules) - before}\n"
            "print(sorted(new - set(sys.stdlib_module_names) - {'behavioral_diff'}))\n"
            "print([m for m in sys.modules if m.startswith('behavioral_diff.adapters')])")
    done = subprocess.run([sys.executable, "-I", "-c", code, str(REPO)], capture_output=True, text=True, check=True)
    assert done.stdout.split() == ["[]", "[]"], done.stdout


def test_action_command_runs(tmp_path):
    """comment/action.yml の run の Python を、cwd に同名のモジュールを置いて実行する。"""
    text = (REPO / "comment" / "action.yml").read_text(encoding="utf-8")
    code = re.search(r"python3 -I -X utf8 -c '([^']+)'", text)[1]
    (tmp_path / "behavioral_diff.py").write_text("raise SystemExit(9)", encoding="utf-8")
    event = tmp_path / "event.json"
    event.write_text("{}", encoding="utf-8")
    env = {**os.environ, "BD_ROOT": str(REPO / "comment" / ".."), "GITHUB_EVENT_PATH": str(event),
           "GITHUB_EVENT_NAME": "workflow_run"}
    done = subprocess.run([sys.executable, "-I", "-X", "utf8", "-c", code], cwd=tmp_path, env=env,
                          capture_output=True, encoding="utf-8")
    assert done.returncode == 0 and "何もしません" in done.stderr, done.stderr


def test_causes_are_listed_and_capped():
    cause = node("Play(Kind::Fast)")
    target = {**node("kind == Kind::Fast", "same", "condition"), "children": [{**node("Jump()"), "slot": "then"}]}
    callers = [function(f"Caller{i}", [cause]) for i in range(12)]
    body = render_comment(report([function("Judge", [target]), *callers]), RUN_URL)
    assert body.count("- きっかけ: ") == 10 and "きっかけはほか2件" in body and "推定です" in body


@pytest.mark.parametrize("conclusion", ["success", "cancelled"])
def test_several_pulls_get_notice_only(fake, conclusion):
    fake.run["conclusion"] = conclusion
    fake.pulls = [fake.pull, {**fake.pull, "number": 6}]
    assert fake.main() == 0
    assert [w[1].split("/")[-2] for w in fake.writes] == ["5", "6"]
    assert all(comment.AMBIGUOUS in body and RUN_URL in body and "Judge" not in body for _, _, body in fake.writes)
    assert not any("artifacts" in path for _, path, _, _ in fake.requests)


@pytest.mark.parametrize("conclusion", ["cancelled", "timed_out"])
def test_cancelled_run_replaces_old_result(fake, conclusion):
    fake.run["conclusion"] = conclusion
    fake.comments = [own(MARKER + " 前の成功", 8)]
    assert fake.main() == 0
    ((method, _, body),) = fake.writes
    assert method == "PATCH" and comment.NO_RESULT in body and "Judge" not in body
    fake.writes, fake.current = [], {"state": "open", "head": {"sha": "c" * 40}}
    assert fake.main() == 0 and fake.writes == []


def test_values_that_decide_condition():
    old = node("lim = 3", "changed", "assign")
    old["before"] = {"text": "lim = 3", "line": 3}
    old["after"] = {"text": "lim = 9", "line": 3}
    condition = {**node("x > lim", "same", "condition"), "children": [{**node("J()"), "slot": "then"}]}
    body = render_comment(report([function("Judge", [old, condition])]), RUN_URL)
    assert "条件の値が決まるところ\n\n- Judge: <code>lim = 3</code> → <code>lim = 9</code>" in body
    assert "<code>J</code>" in body and "推定です" in body
    added = node("lim = 9", "added", "assign")
    many = [function(f"Set{i}", [added]) for i in range(7)]
    body = render_comment(report([function("Judge", [condition]), *many]), RUN_URL)
    assert body.count(": <code>lim = 9</code>") == 5 and "- ほか2件" in body and "→ <code>" not in body


def test_config_change_without_functions():
    value = report([], [{"kind": "config_changed", "path": None, "message": "構成", "detail": ""}])
    value["config_changes"] = [{"units": [f"u{i}.cpp" for i in range(7)]}]
    comment.check_report(value, HEAD)
    body = render_comment(value, RUN_URL)
    assert "構造差分は 0件" in body and "未確認" not in body
    assert "コンパイル条件などの構成が変わりました（影響する解析単位 7件: u0.cpp, " in body


def test_new_and_removed_functions_are_listed_by_name():
    added = [function(f"New{i}", [node("Secret()")], "added") for i in range(35)]
    body = render_comment(report([*added, function("Old", match="removed")], [warning()]), RUN_URL)
    assert "解析できた範囲では、既存の関数に変更はありません。新規関数 35件、削除した関数 1件" in body
    assert "<summary>新規関数 35件</summary>" in body and "ほか5件" in body and "- Old（src/a.cpp）" in body
    assert "未確認の範囲 1件" in body and "Secret" not in body and "| どこで" not in body
    body = render_comment(report([function("Judge"), *added]), RUN_URL)
    table = [line for line in body.splitlines() if line.startswith("| ")]
    assert any("Judge" in line for line in table) and not any("New" in line for line in table)


@pytest.mark.parametrize("limit, size", [("MAX_FUNCTIONS", 1), ("MAX_NODES", 3)])
def test_too_large_to_draw(fake, monkeypatch, limit, size):
    monkeypatch.setattr(comment, limit, size)
    fake.zip = archive(report(conditions(2), [warning()]))
    assert fake.main() == 0
    body = fake.writes[0][2]
    assert "変更が大きすぎてコメントには表示できません" in body and "変更した関数 2" in body
    assert "未確認の範囲 1件" in body and RUN_URL in body and "Do0" not in body


# ---- シグネチャと、今の構成で無効な部分


def signature(name, before="f(int)", after="f(long)", returns=("void", "void"), flow=None):
    return {**function(name, flow or [node("x", "same")], "signature_changed"),
            "before_display": before, "after_display": after,
            "before_returns": returns[0], "after_returns": returns[1]}


def hidden(*ranges):
    return [{"side": side, "start": start, "end": end} for side, start, end in ranges]


def test_signature_changes_are_listed():
    value = report([signature("A"), signature("B", "B()", "B()", ("int", "long")), signature("C", "C()", "C()")])
    comment.check_report(value, HEAD)
    body = render_comment(value, RUN_URL)
    assert "#### 宣言が変わった関数" in body and "<summary>宣言が" not in body
    assert "| A | f(int) | f(long) |" in body
    assert "| B | int B() | long B() |" in body
    assert "| C | C() | 関数の宣言（修飾子、既定引数、型の別名など）が変わっています。表示名は同じです |" in body
    assert body.index("### 関数の詳細") < body.index("宣言が変わった関数") < body.index("### 動作差分")
    body = render_comment(report([signature(f"F{i}") for i in range(40)]), RUN_URL)
    assert "<summary>宣言が変わった関数 40件</summary>" in body and "ほか10件" in body


def test_inactive_changes_are_told_for_functions_with_and_without_chart():
    drawn = {**function("Drawn"), "inactive_changes": hidden(("after", 236, 244), ("after", 340, 352))}
    still = {**function("Still", [node("x", "same")]), "inactive_changes": hidden(("before", 7, 7), ("after", 8, 9))}
    many = {**function("Many"), "inactive_changes": hidden(*[("after", i * 3, i * 3 + 1) for i in range(1, 9)])}
    new = {**function("New", match="added"), "inactive_changes": hidden(("after", 1, 3))}
    value = report([drawn, still, many, new])
    comment.check_report(value, HEAD)
    body = render_comment(value, RUN_URL)
    note = ("この図に出ていない変更: プリプロセッサの行（<code>&#35;\u200bifdef</code> など）か、今の構成で無効な部分の"
            "変更後 236〜244行、340〜352行")
    assert note in body and body.index("**Drawn**") < body.index(note) < body.index("```mermaid", body.index("**Drawn**"))
    listed = body.split("図に出ないプリプロセッサの行か、無効な部分の変更がある関数")[1]
    assert "- Still: " in listed and "の変更前 7行、変更後 8〜9行" in listed and "- Drawn" not in listed
    assert "、ほか3件" in body and "図に出ない変更: プリプロセッサの行" in body.split("新規関数 1件</summary>")[1]


def test_long_notes_stay_within_limit():
    functions = []
    for i in range(150):
        item = signature(f"F{i}" + "x" * 100, "f(" + "@" * 400 + ")", "g(" + "#" * 400 + ")",
                         flow=conditions(1, 10, "value" * 20)[0]["flow"])
        item["inactive_changes"] = hidden(*[("after", 100_000 * k, 100_000 * k + 5) for k in range(1, 9)])
        functions.append(item)
    functions += [{**function(f"New{i}" + "y" * 200, match="added"), "inactive_changes": hidden(("after", 1, 2))}
                  for i in range(100)]
    body = render_comment(report(functions, [warning("@" * 500, detail="#" * 500)] * 60), RUN_URL)
    assert len(body) <= MAX_LENGTH and "宣言が変わった関数 150件" in body
    assert "図に出ないプリプロセッサの行" in body and body.count("<details>") == body.count("</details>")


def test_hostile_signature():
    evil = "@user #12 </details> a|b <img src=x> http://x.example `q` $x$"
    value = report([signature(evil, evil, evil + "2", (evil, evil + "x"))])
    body = render_comment(value, RUN_URL)
    shown = re.sub(r"&#\d+;", "", re.sub(r"```mermaid\n.*?\n```", "", body, flags=re.S))
    for raw in ("@user", "#12", "<img", "http://", "$x$", "a|b"):
        assert raw not in shown.replace(MARKER, ""), raw
    assert body.count("</details>") == body.count("<details>")


@pytest.mark.parametrize("key, value", [
    ("before_returns", 1), ("after_display", ["x"]), ("inactive_changes", "x"),
    ("inactive_changes", [{"side": "both", "start": 1, "end": 2}]),
    ("inactive_changes", [{"side": "after", "start": "1", "end": 2}]),
    ("inactive_changes", [{"side": "after", "start": 3, "end": 2}]),
])
def test_new_items_are_checked(key, value):
    with pytest.raises(ValueError):
        comment.check_report(report([{**function(), key: value}]), HEAD)


def test_old_report_without_new_items():
    old = {**function(match="signature_changed"), "before_display": "f(int)", "after_display": "f(long)"}
    comment.check_report(report([old]), HEAD)
    body = render_comment(report([old]), RUN_URL)
    assert "| Judge | f(int) | f(long) |" in body and "ifdef" not in body


def test_notes_do_not_depend_on_report_ids():
    drawn = {**function("Drawn"), "id": "same", "inactive_changes": hidden(("after", 1, 2))}
    still = {**function("Still", [node("x", "same")]), "id": "same", "inactive_changes": hidden(("after", 5, 6))}
    body = render_comment(report([drawn, still]), RUN_URL)
    assert "- Still: " in body and "- Drawn: " not in body


def test_long_signature_that_looks_the_same_is_marked():
    head = "f(" + "unsigned long long, " * 30
    body = render_comment(report([signature("A", head + "int)", head + "char)")]), RUN_URL)
    assert "（省略された後半が異なります） |" in body


def unchecked_rows(body):
    part = body.split("<summary>未確認の範囲の一覧</summary>")[1].split("</details>")[0]
    return [line for line in part.splitlines() if line.startswith("| ") and not line.startswith("| 内容")]


def test_same_warnings_are_grouped():
    warnings = [warning(f"f{i}.cpp") for i in range(60)]
    warnings += [{**warning("z.h", detail=""), "message": "別の内容"}, {**warning(None, detail="理由2"), "message": "別の内容"}]
    body = render_comment(report(warnings=warnings), RUN_URL)
    first, second = unchecked_rows(body)
    assert first.startswith("| 解析できませんでした | 60 | f0.cpp（理由）<br>f1.cpp（理由）<br>") and first.endswith("<br>ほか40件 |")
    assert "f19.cpp" in first and "f20.cpp" not in first
    assert second == "| 別の内容 | 2 | z.h<br>理由2 |" and "未確認の範囲 62件" in body


def test_many_long_kinds_of_warnings_stay_within_limit():
    warnings = [{**warning("@" * 500, detail="#" * 500), "message": f"{i}" + "|" * 200} for i in range(30) for _ in range(25)]
    body = render_comment(report(warnings=warnings), RUN_URL)
    rows = unchecked_rows(body)
    assert len(body) <= MAX_LENGTH and sum(map(len, rows)) + len(rows) <= comment_md.MAX_UNCHECKED_LENGTH
    hidden_kinds, hidden_count = map(int, re.search(r"ほか(\d+)種類 (\d+)件", body).groups())
    assert len(rows) + hidden_kinds == 30
    assert sum(int(row.split(" | ")[1]) for row in rows) + hidden_count == 750


def test_declaration_change_is_not_called_a_type_change():
    body = render_comment(report([signature("A", "A()", "A()", flow=[])]), RUN_URL)
    assert "関数の宣言を変更" in body and "引数や戻り値" not in body


# ---- 変更の流れの図


def with_context(functions, change=None, info=None, warnings=()):
    """functions の変更を単位に分け、空の context を付けた report。change と info で中身を足す。"""
    for i, f in enumerate(functions):
        f["id"] = f"F{i}"
    value = report(functions, warnings)
    units = Plan(functions, {}).units
    sides = {side: {"functions": {}, "outer": {}, "types": {}, "present": []} for side in ("before", "after")}
    for unit in units:
        for side in sides.values():
            entry = side["functions"].setdefault(unit["function"], {"doc": None, "callers": [], "changes": {}})
            entry.update(info or {})
            entry["changes"][unit["id"]] = dict(change or {})
    value["context"] = {"units": units, **sides}
    return value


def split_units_of(value) -> list:
    return [u for f in value["functions"] if f["match"] not in ("added", "removed") for u in split_units(f["flow"])]


def many_functions(count, places=1):
    # 条件が違う所の追加は、別々の単位になる
    return [function(f"Pool::F{i}", [{**node(f"c{j}", "same", "condition"),
                                      "children": [{**node(f"Do{i}_{j}()"), "slot": "then"}]} for j in range(places)])
            for i in range(count)]


def totals(text: str) -> int:
    """題と、図にしなかったものの「N関数・Kか所」の K の合計。添え書きの残りは題の数に含まれる。"""
    return sum(int(k) for k in re.findall(r"（[^（）]*?\d+関数・(\d+)か所）", text))


def test_story_replaces_the_map_and_the_folded_flowcharts():
    value = with_context([function("Player::Jump", [node("Old()", "removed"), node("New()")]), function("Other")])
    body = render_comment(value, RUN_URL)
    assert "### 変更マップ" in body and "🟥 変更前" in body and "### 動作差分" in body
    assert "subgraph" not in body and "フローチャート 1件" not in body and "### 関数の詳細" not in body
    result = stories.render(value)
    assert result.drawn + result.written == len(value["context"]["units"])
    assert not re.search("品質|複雑さ|共通処理", body)


@pytest.mark.parametrize("count,places", [(1, 1), (10, 1), (3, 12), (40, 4)])
def test_every_change_is_drawn_or_counted(count, places):
    value = with_context(many_functions(count, places))
    result = stories.render(value)
    text = "\n".join(result.lines)
    assert result.drawn + result.written == len(split_units_of(value)) == count * places
    assert totals(text) == count * places
    assert len(charts(text)) <= stories.MAX_CHARTS and len(text) <= stories.MAX_LENGTH
    assert len(render_comment(value, RUN_URL)) <= MAX_LENGTH


def test_stories_stay_within_limit_and_count_what_does_not_fit():
    functions = [function(f"F{i}", [node(f"Call{i}_{j}_" + "x" * 180 + "()") for j in range(40)]) for i in range(30)]
    value = with_context(functions, {"docs": ["説明" * 200] * 2, "next": "y" * 400})
    result = stories.render(value)
    assert result.drawn + result.written == len(value["context"]["units"])
    assert len("\n".join(result.lines)) <= stories.MAX_LENGTH
    assert len(render_comment(value, RUN_URL)) <= MAX_LENGTH
    small = stories.render(value, 600)
    assert small.drawn == 0 and small.written == 30 and "1つの関数だけで終わる変更（30関数・30か所）" in "\n".join(small.lines)


def test_story_shares_a_new_name_across_functions_and_shows_doc_loop_and_colors():
    functions = [function(f"Physics::{n}", [node(f"events.push_back(MakeEvent({n}))")]) for n in ("A", "B")]
    functions.append(function("MakeEvent", match="added"))
    value = with_context(functions, {"chain": [{"kind": "loop", "text": "bodies の1つごと", "doc": "全部見る",
                                                "count": "bodies"}], "docs": ["衝突イベント を追加"]},
                         {"doc": "物理の更新"})
    value["context"]["after"]["present"] = ["MakeEvent"]
    value["context"]["after"]["single"] = ["MakeEvent"]
    value["context"]["after"]["functions"]["F2"] = {"doc": "出来事を作る", "callers": [], "changes": {}}
    text = "\n".join(stories.render(value).lines)
    assert "🟩 追加 <code>MakeEvent</code>（2関数・2か所）" in text and len(charts(text)) == 1
    for part in ("物理の更新", "全部見る", "bodies の1つごと", "衝突イベント を追加",
                 "出来事を作る", "classDef added"):
        assert part in text
    assert set(re.findall(r"fill:(#\w+)", text)) <= {"#ffffff", "#ffebe9", "#dafbe1"}


def test_story_says_when_callers_cannot_be_told():
    value = with_context([function("Pool::Add")], info={"callers": None})
    assert "同じ名前の関数があり、呼び出し元を特定できていない: Pool::Add" in "\n".join(stories.render(value).lines)
    value = with_context([function("Pool::Add")])
    assert "特定できていない" not in "\n".join(stories.render(value).lines)


def test_story_follows_callers_from_the_entry():
    value = with_context([function("Leaf")])
    step = {"kind": "if", "text": "ready のとき", "doc": None, "count": None}
    for side in ("before", "after"):
        value["context"][side]["functions"]["F0"]["callers"] = [{"name": "Entry", "path": "a.cpp", "chain": [step]}]
        value["context"][side]["outer"]["Entry"] = {"doc": "入口", "callers": []}
    text = "\n".join(stories.render(value).lines)
    assert text.index("入口") < text.index("ready のとき") < text.index("Jump()")


HOSTILE = ('<!-- behavioral-diff --> @team `x` ```mermaid <script>alert(1)</script> [a](https://evil.example) '
           'www.evil.example #1 "]; click n1 "https://evil.example"')


def test_story_escapes_hostile_strings():
    functions = [function(HOSTILE, [node(HOSTILE)]), function("B::" + HOSTILE, [node(HOSTILE, "removed")])]
    step = {"kind": "loop", "text": HOSTILE, "doc": HOSTILE, "count": HOSTILE}
    value = with_context(functions, {"chain": [step], "docs": [HOSTILE], "undocumented": [HOSTILE],
                                     "next": HOSTILE, "guard": HOSTILE}, {"doc": HOSTILE})
    value["context"]["after"]["present"] = [HOSTILE]
    result = stories.render(value)
    assert result is not None
    body = render_comment(value, RUN_URL).replace(MARKER, "").replace(f"]({RUN_URL})", "")
    for bad in ("<!--", "<script", "@team", "](https://evil", "https://evil"):
        assert bad not in body
    assert "www.evil" not in re.sub(r"```mermaid.*?```", "", body, flags=re.S)  # 図の中はリンクにならない
    for chart in charts(body):
        assert "```" not in chart and '"]; click' not in chart


@pytest.mark.parametrize("broken", [
    None, "x", [], {}, {"units": "x"}, {"units": [{"function": "nope"}], "before": {}, "after": {}},
    {"units": [{"function": "F0", "id": "U1", "kind": "edit", "before": [], "after": [[9]]}], "before": {}, "after": {}},
    {"units": [{"function": "F0", "id": "U1", "kind": "edit", "before": [], "after": [["0"]]}], "before": {}, "after": {}},
    {"units": [{"function": "F0", "id": "U1", "kind": "edit", "before": [], "after": [[-1]]}], "before": {}, "after": {}},
    {"units": [{"function": "F0", "id": "U1", "kind": "added", "before": [], "after": [[0]]}],
     "before": {}, "after": {"functions": {"F0": {"callers": [1]}}}},
    {"units": [{"function": "F0", "id": "U1", "kind": "added", "before": [], "after": [[0]]}],
     "before": {}, "after": {"types": {"T": {"members": 5}}}},
    {"units": [{}] * 30_000, "before": {}, "after": {}},
])
def test_broken_context_gives_the_same_comment_as_without_context(broken):
    plain = report([function("Judge"), function("Other")])
    for i, f in enumerate(plain["functions"]):
        f["id"] = f"F{i}"
    value = {**plain, "context": broken}
    assert stories.render(value) is None
    assert render_comment(value, RUN_URL) == render_comment(plain, RUN_URL)


def test_context_failure_is_not_an_unchecked_range():
    failed = {"kind": "context_failed", "path": None, "message": "図の材料を作れませんでした", "detail": "x"}
    value = report(warnings=[failed])
    value["context"] = None
    body = render_comment(value, RUN_URL)
    line = "変更の流れの図は作れませんでした（x）\n\n"
    assert line in body and body.replace(line, "") == render_comment(report(), RUN_URL)


def test_guarded_removal_is_not_called_removed():
    removed = node("Begin()", "removed")
    removed["guard"] = "PROFILE"
    value = function("Frame", [removed, node("Draw()", "same")])
    value["changes"] = [{"kind": "call_removed", "before": {"path": "a.cpp", "line": 3, "text": "Begin()"},
                         "after": None, "guard": "PROFILE"}]
    value |= {"adapter": "x", "structure": {"branches": {"before": 0, "after": 0}, "state_accesses": [],
                                            "unresolved_accesses": [], "lines": {"added": 0, "removed": 1}}}
    body = render_comment(report([value]), RUN_URL)
    assert "PROFILE のビルドだけに" in body
    summary = render_summary(report([value], unchanged=0) | {"title": "t", "adapters": [],
                                                              "summary": dict(report([value])["summary"],
                                                                              unchanged=0, outside_changed=0)})
    assert "PROFILE のビルドだけに: Begin()" in summary and "削除: Begin()" not in summary
    assert "PROFILE のビルドだけに" in flowchart.chart(value["flow"])
    story = "\n".join(stories.render(with_context([value], {"guard": "PROFILE"})).lines)
    assert "<code>PROFILE</code> のビルドでだけ動くようになった処理" in story and "classDef removed" not in story


def story_text(value) -> str:
    """図の中身を、読める形にしたもの。"""
    result = stories.render(value)
    assert result is not None
    return re.sub(r"#(\d+);", lambda m: chr(int(m[1])), "\n".join(result.lines))


def real_flow(before, after):
    def nodes(texts):
        return [facts.Node(str(i), None, "body", i, "call", t, t, i + 1, i + 1, 0, children=[])
                for i, t in enumerate(texts)]
    return treediff.diff(nodes(before), nodes(after))


@pytest.mark.parametrize("before,after,moved", [
    (["Lock()", "Write()"], ["Write()", "Lock()"], "Lock()"),
    (["Load()", "Use()", "Free()"], ["Free()", "Load()", "Use()"], "Free()"),
])
def test_story_draws_a_change_of_order(before, after, moved):
    text = story_text(with_context([function("P::A", real_flow(before, after))]))
    assert "順序が変わる前<br>" + moved in text and "順序が変わった後<br>" + moved in text
    assert "書き方は同じ" not in text


def test_story_title_says_when_only_some_changes_are_guarded():
    value = with_context([function("P::A", [node("On()", "removed"),
                                            node("c", "same", "condition", children=[node("Fire()")])])])
    for unit in value["context"]["units"]:
        if unit["before"]:
            value["context"]["after"]["functions"]["F0"]["changes"][unit["id"]] = {"guard": "DBG"}
    text = story_text(value)
    assert "<code>DBG</code> のビルドだけに囲まれた処理（1か所）と、ほかの変更（1か所）（1関数・2か所）" in text
    assert "ビルドでだけ動く" not in text


def test_story_keeps_functions_with_the_same_name_apart():
    value = with_context([function("P::Go", [node("One()")]), function("P::Go", [node("Two()")])])
    for i, doc in enumerate(("整数を渡す", "文字列を渡す")):
        value["context"]["after"]["functions"][f"F{i}"].update(
            doc=doc, callers=[{"name": f"Caller{i}", "path": "a", "chain": []}])
    charts_ = charts("\n".join(stories.render(value).lines))
    assert len(charts_) == 2
    first, second = (re.sub(r"#(\d+);", lambda m: chr(int(m[1])), c) for c in charts_)
    assert "整数を渡す" in first and "Caller0" in first and "文字列を渡す" not in first
    assert "文字列を渡す" in second and "Caller1" in second


def test_story_only_drops_a_caller_with_exactly_the_same_name():
    value = with_context([function("Player::Update")])
    value["context"]["after"]["functions"]["F0"]["callers"] = [{"name": "Game::Update", "path": "a", "chain": []}]
    assert "Game::Update" in story_text(value)


def test_story_counts_unresolved_callers_and_prefers_production_code():
    value = with_context([function("P::Leaf")], info={"callers_unresolved": 3})
    value["context"]["after"]["functions"]["F0"]["callers"] = [
        {"name": "TestLeaf", "path": "tests/a.cpp", "chain": [], "test": True},
        {"name": "Entry", "path": "src/a.cpp", "chain": [], "test": False}]
    text = story_text(value)
    assert "ほか特定できない 3か所" in text and "ほか1か所からも呼ばれる" in text
    assert "Entry" in text and "TestLeaf" not in text


def test_story_calls_a_function_new_only_when_the_adapter_found_one_definition():
    value = with_context([function("P::A", [node("n = v.size()")]), function("Pool::size", match="added")])
    assert "は新しい関数" not in story_text(value)
    value["context"]["after"]["single"] = ["size"]
    assert "size は新しい関数" in story_text(value)


def test_story_says_undocumented_only_when_told():
    assert "説明コメントがない" not in story_text(with_context([function("P::A")]))
    assert "説明コメントがない: P::A" in story_text(with_context([function("P::A")], info={"undocumented": True}))


def test_story_shows_the_difference_when_both_boxes_would_read_the_same():
    value = with_context([function("P::A", [node("Set(1)", "removed"), node("Put(2)", "removed"),
                                            node("Set(3)"), node("Put(4)")])])
    text = story_text(value)
    assert "違う部分: 1" in text and "違う部分: 3" in text
    long = "a" * 60
    value = with_context([function("P::A", [node(long + " && x", "removed", "condition"),
                                            node(long + " && y", "added", "condition")])])
    text = story_text(value)
    assert "…<br>x\"" in text and "…<br>y\"" in text
    cut = "Foo(" + "a, " * 80 + "…"
    value = with_context([function("P::A", [node(cut, "changed")])])
    text = story_text(value).replace("<br>", "")
    assert "省略された後半が異なります" in text and "書き方は同じ" not in text


def test_story_rejects_units_that_do_not_match_the_flow():
    value = with_context([function("P::A"), function("P::B", [node("Del()", "removed")])])
    value["context"]["units"] = value["context"]["units"][:1]
    assert stories.render(value) is None


@pytest.mark.parametrize("flow_", [
    lambda i: [node('"' + "\\" * 20000)],
    lambda i: [node("static_cast<int>(" * 5000)],
    lambda i: [node(f"c{j}", "same", "condition", children=[node(f"D{i}_{j}()")]) for j in range(20)],
    lambda i: [node(f"c{j}", "same", "condition", children=[node(f"Nm{i}_{j // 2}(){j}")]) for j in range(20)],
])
def test_story_stays_fast_on_hostile_and_huge_input(flow_):
    value = with_context([function(f"P::F{i}", flow_(i)) for i in range(1000)][: 1 if len(flow_(0)) == 1 else 1000])
    started = time.monotonic()
    result = stories.render(value)
    assert time.monotonic() - started < 15
    assert result.drawn + result.written == len(value["context"]["units"])


def test_story_caps_the_kinds_of_unchanged_writing():
    functions = [function(f"P::F{i}", [node(f"MACRO_{'X' * 40}_{i}(1)", "removed"),
                                       node(f"MACRO_{'X' * 40}_{i}(1)")]) for i in range(1500)]
    text = story_text(with_context(functions))
    assert "ほか 1496種類（1496か所）" in text and len(text) < 3000


def test_comment_that_still_does_not_fit_falls_back(monkeypatch):
    monkeypatch.setattr(comment_md, "MAX_LENGTH", 300)
    assert "変更が大きすぎて" in render_comment(with_context([function("P::A", [node("X" * 200 + "()")])]), RUN_URL)


def test_long_unchanged_conditions_get_their_own_white_box():
    condition = " && ".join(["someVeryLongFlagName"] * 4)
    value = with_context([function("P::A", [node("Old()", "removed"), node("New()")])],
                         {"chain": [{"kind": "if", "text": condition + " のとき", "doc": "条件の説明その一",
                                     "count": None}]})
    chart = charts("\n".join(stories.render(value).lines))[0]
    boxes = dict(re.findall(r'(n\d+)\["(.*)"\]', chart))
    colored = [n for names, css in re.findall(r"^class (\S+) (removed|added)$", chart, re.M) for n in names.split(",")]
    assert colored and not any("someVery" in boxes[n] for n in colored)


def test_elided_lambda_keeps_the_parentheses_closed():
    assert short("world.Query<A>().Each([&](A& a) {…") == "world.Query().Each(…)"


def test_story_leaves_room_for_the_buttons_under_the_last_column():
    """GitHub は図の右下に拡大・移動ボタンを重ねるので、右の列の最後を空ける。"""
    from behavioral_diff.report.stories import Chart

    def chart(*links):
        made = Chart()
        for _ in range(max(max(pair) for pair in links)):
            made.box([("x", False)], "plain")
        for a, b in links:
            made.link(f"n{a}", f"n{b}")
        return made.text()

    assert "space" not in chart((1, 2), (1, 3))  # 2列なら重ならない
    deep = chart((1, 2), (2, 3), (1, 4), (4, 5), (1, 6))
    assert "n4 ~~~ space" in deep and deep.count("~~~") == 1 and "style space fill:none,stroke:none" in deep
    assert chart(*((i, i + 1) for i in range(1, 9))).count("#160;") == 8
    assert "space" in chart((1, 2), (2, 3), (3, 1))  # 循環があっても終わる


def outside_change(**over):
    side = {"path": "a.h", "line": 1, "end_line": 1, "text": "int x", "access": None, "label": "メンバ変数"}
    return {"op": "added", "kind": "member", "label": "メンバ変数", "scope": "T", "name": "x", "doc": None,
            "function_id": None, "children": [], "before": None, "after": side, **over}


def with_outside(*entries, **summary):
    value = report(**summary)
    value["files"] = [{"path": "a.h", "status": "modified", "outside_changes": list(entries), "outside_omitted": 0}]
    return value


def test_outside_changes_are_checked():
    comment.check_report(with_outside(outside_change(children=[{"kind": "member", "label": "x", "count": 2}]),
                                      outside_items=1), HEAD)
    old = report()  # 古い report.json には項目がない
    old["files"] = [{"path": "a.h"}]
    comment.check_report(old, HEAD)
    for bad in (outside_change(name=1), outside_change(children=None), outside_change(after={"path": "a.h"}),
                outside_change(function_id=2), "text"):
        with pytest.raises(ValueError):
            comment.check_report(with_outside(bad), HEAD)
    for key in ("path", "status"):
        broken = with_outside(outside_change())
        broken["files"][0][key] = ["x"]
        with pytest.raises(ValueError):
            comment.check_report(broken, HEAD)
    with pytest.raises(ValueError):
        comment.check_report(with_outside(outside_items="1"), HEAD)
    with pytest.raises(comment.TooLarge):
        comment.check_report(with_outside(*[outside_change()] * 50_001), HEAD)


def test_outside_change_shapes_are_checked():
    side = outside_change()["after"]
    good = [outside_change(op=op, before=side) for op in ("changed", "moved", "reordered")]
    good += [outside_change(op="removed", before=side, after=None), outside_change(text_same=True),
             outside_change(after={**side, "scope": "a"})]
    for entry in good:
        comment.check_report(with_outside(entry), HEAD)
    for bad in (outside_change(op="copied"), outside_change(before=side), outside_change(op="removed"),
                outside_change(op="changed"), outside_change(op="moved", after=None, before=side),
                outside_change(text_same="yes"), outside_change(after={**side, "scope": 1})):
        with pytest.raises(ValueError):
            comment.check_report(with_outside(bad), HEAD)
    children = [{"kind": "member", "label": "x", "count": 1}] * 25_000
    with pytest.raises(comment.TooLarge):
        comment.check_report(with_outside(outside_change(children=children), outside_change(children=children)), HEAD)
